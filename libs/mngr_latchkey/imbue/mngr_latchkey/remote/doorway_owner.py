"""One request to the owner side of a machine's doorway, carried by one remote command.

A machine's doorway (``libs/doorway``) answers its owner on a socket only root
can open. A desktop reaches it the way it reaches everything else on the
machine: a command run on the machine's outer host, here ``curl`` against the
socket. The command reads the machine's generation first, so a machine that
runs no doorway, or software newer than this build drives, is told apart in
the same round trip.

The five documents go to the same socket and are not sent from here: they
carry a machine's secrets and are this plugin's own business
(:mod:`imbue.mngr_latchkey.remote._machine`).

Two owner operations are this plugin's own business too, and are sent from
here: the announcement of this computer to a machine whose doorway names it
(:func:`announce_device_by_operation`), and the opening and closing of a
machine's signed listener with its workspace's web access
(:func:`set_web_access_by_operation`).
"""

import base64
import binascii
import json
import re
import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from loguru import logger
from pydantic import ConfigDict
from pydantic import Field
from pydantic import ValidationError

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.primitives import HostId
from imbue.mngr.utils.command_logging import commands_kept_out_of_logs
from imbue.mngr_latchkey.core import summarize_latchkey_failure
from imbue.mngr_latchkey.devices import DeviceRecord
from imbue.mngr_latchkey.remote._machine import ANSWER_PREFIX
from imbue.mngr_latchkey.remote._machine import COMMAND_TRANSPORT_FAILURES
from imbue.mngr_latchkey.remote._machine import DOORWAY_MACHINE_GENERATION
from imbue.mngr_latchkey.remote._machine import DOORWAY_OWNER_SOCKET_PATH
from imbue.mngr_latchkey.remote._machine import DOORWAY_OWNER_URL_PREFIX
from imbue.mngr_latchkey.remote._machine import MACHINE_GENERATION_FILE
from imbue.mngr_latchkey.remote._machine import MAX_REMOTE_COMMAND_BYTES
from imbue.mngr_latchkey.remote._machine import OUTCOME_DONE_MARKER
from imbue.mngr_latchkey.remote._machine import REMOTE_LATCHKEY_TIMEOUT_SECONDS
from imbue.mngr_latchkey.remote._machine import SECRET_BEARING_COMMAND_LOG_REASON
from imbue.mngr_latchkey.remote._machine import is_machine_newer_outcome
from imbue.mngr_latchkey.remote._machine import machine_generation_check
from imbue.mngr_latchkey.remote.errors import DoorwayDownSnapshot
from imbue.mngr_latchkey.remote.errors import DoorwayNotRunningError
from imbue.mngr_latchkey.remote.errors import DoorwayOperationNotServedError
from imbue.mngr_latchkey.remote.errors import DoorwayOwnerRequestError
from imbue.mngr_latchkey.remote.errors import DoorwayOwnerRequestTimeoutError
from imbue.mngr_latchkey.remote.errors import MachineHasNoDoorwayError
from imbue.mngr_latchkey.remote.errors import MachineNewerError
from imbue.mngr_latchkey.remote.errors import MachineTransferError
from imbue.mngr_latchkey.remote.errors import SentToMachine
from imbue.mngr_latchkey.remote.package import DOORWAY_PACKAGE_NAME

# The owner side's paths all start with this, under the socket's root.
DOORWAY_OWNER_PATH_PREFIX: Final[str] = "doorway/v1/"

# The last stdout line of a command that found a machine that runs no doorway and so sent nothing.
OUTCOME_NO_DOORWAY_MARKER: Final[str] = f"{ANSWER_PREFIX}OUTCOME=NO_DOORWAY"
# The last stdout line of a command whose doorway took the request and did not answer in time.
OUTCOME_TIMED_OUT_MARKER: Final[str] = f"{ANSWER_PREFIX}OUTCOME=TIMED_OUT"
# The last stdout line of a command that found the doorway's owner socket missing or not listening, and so sent
# nothing. The lines before it describe the doorway's unit and updater (:class:`DoorwayDownSnapshot`).
OUTCOME_DOORWAY_NOT_RUNNING_MARKER: Final[str] = f"{ANSWER_PREFIX}OUTCOME=DOORWAY_NOT_RUNNING"

# The operation a desktop announces itself to a machine with, as the machine names it and as its path.
DEVICES_ANNOUNCE_OPERATION: Final[str] = "devices.announce"
_DEVICES_ANNOUNCE_PATH: Final[str] = f"{DOORWAY_OWNER_PATH_PREFIX}devices/announce"
# The operation that opens and closes a doorway's signed listener, as a doorway names it and as its path. The
# signed listener is the one that serves the owner's operations to a client that signs its requests.
WEB_ACCESS_OPERATION: Final[str] = "machine.web-access"
WEB_ACCESS_PATH: Final[str] = f"{DOORWAY_OWNER_PATH_PREFIX}machine/web-access"
_SIGNED_LISTENER_MEMBER: Final[str] = "signed_listener"
_FIRST_FAILURE_STATUS_CODE: Final[int] = 400
# What a doorway answers at a path none of its routes serves.
_NOT_SERVED_STATUS_CODE: Final[int] = 404

_STATUS_ANSWER: Final[str] = "STATUS"
_CONTENT_TYPE_ANSWER: Final[str] = "CONTENT_TYPE"
_BODY_ANSWER: Final[str] = "BODY"

# Under the remote command's own timeout, so a doorway that does not answer is curl's failure to report.
_CURL_TIMEOUT_SECONDS: Final[int] = 55
# What curl exits with when that time runs out. The command says so in its output: the host layer
# reports whether a command succeeded, and not what it exited with.
_CURL_TIMEOUT_EXIT_CODE: Final[int] = 28
# What curl exits with when nothing accepts its connection (CURLE_COULDNT_CONNECT): for the owner
# socket, a doorway that is not running or not listening yet.
_CURL_COULD_NOT_CONNECT_EXIT_CODE: Final[int] = 7
# The shell function the command defines that describes a doorway that is not running and ends the command.
_DESCRIBE_DOORWAY_DOWN: Final[str] = "_dw_describe_doorway_down"
_ON_CURL_FAILURE: Final[str] = (
    "{ _dw_status=$?; "
    f'[ "$_dw_status" -eq {_CURL_COULD_NOT_CONNECT_EXIT_CODE} ] && {_DESCRIBE_DOORWAY_DOWN}; '
    f'[ "$_dw_status" -ne {_CURL_TIMEOUT_EXIT_CODE} ] && exit "$_dw_status"; '
    f"printf '%s\\n' '{OUTCOME_TIMED_OUT_MARKER}'; exit 0; }}"
)

# What a doorway that is not running is described with: the doorway's unit, and what its package's updater was
# doing. The paths are the doorway package's (``libs/doorway/package/build.mjs``).
DOORWAY_UNIT_NAME: Final[str] = "imbue-doorway"
DOORWAY_UPDATER_UNIT_NAME: Final[str] = "imbue-doorway-update"
DOORWAY_UPDATE_STATE_DIRECTORY: Final[Path] = Path("/var/lib/imbue-doorway/update")
# The updater writes this when a run starts and removes it when the run records its outcome.
DOORWAY_UPDATE_UNFINISHED_FILE: Final[Path] = DOORWAY_UPDATE_STATE_DIRECTORY / "unfinished"
DOORWAY_STARTED_PACKAGE_VERSION_FILE: Final[Path] = Path("/usr/lib/imbue-doorway/.started-package-version")
_DOORWAY_UNIT_PROPERTIES: Final[tuple[str, ...]] = (
    "ActiveState",
    "SubState",
    "Result",
    "ExecMainCode",
    "ExecMainStatus",
    "NRestarts",
    "ActiveEnterTimestampMonotonic",
    "InactiveEnterTimestampMonotonic",
)
_UPDATER_UNIT_PROPERTIES: Final[tuple[str, ...]] = ("ActiveState", "Result")
_DOWN_UNIT_ANSWER: Final[str] = "DOWN_UNIT"
_DOWN_UPTIME_ANSWER: Final[str] = "DOWN_UPTIME"
_DOWN_NOW_ANSWER: Final[str] = "DOWN_NOW"
_DOWN_UPDATER_UNIT_ANSWER: Final[str] = "DOWN_UPDATER_UNIT"
_DOWN_UPDATE_UNFINISHED_ANSWER: Final[str] = "DOWN_UPDATE_UNFINISHED"
_DOWN_UPDATE_STATE_WRITTEN_AT_ANSWER: Final[str] = "DOWN_UPDATE_STATE_WRITTEN_AT"
_DOWN_STARTED_VERSION_ANSWER: Final[str] = "DOWN_STARTED_VERSION"
_DOWN_INSTALLED_VERSION_ANSWER: Final[str] = "DOWN_INSTALLED_VERSION"
# A version as dpkg allows one, kept short: anything else the machine printed is not reported.
_PACKAGE_VERSION_PATTERN: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9.+:~_-]{1,64}")
_UNIT_STATE_PATTERN: Final[re.Pattern[str]] = re.compile(r"[a-z-]{1,32}")
_MICROSECONDS_PER_SECOND: Final[float] = 1_000_000.0
_BODY_END_MARKER: Final[str] = "MNGR_LATCHKEY_BODY_END"


class DoorwayOwnerRequest(FrozenModel):
    """A request for the owner side of a machine's doorway."""

    method: str = Field(description="The HTTP method.")
    path: str = Field(description="The path under the socket's root, with no leading slash and no query.")
    query: str = Field(default="", description="The query string as it is sent, escapes included, or empty.")
    headers: Mapping[str, str] = Field(default_factory=dict, description="The headers to send.")
    body: bytes = Field(default=b"", description="The request's body.")


class DoorwayOwnerResponse(FrozenModel):
    """What the doorway answered."""

    status_code: int = Field(description="The HTTP status.")
    content_type: str | None = Field(description="The answer's Content-Type, when it has one.")
    body: bytes = Field(description="The answer's body.")


class SignedListenerStatus(FrozenModel):
    """What a doorway says of its signed listener."""

    # A newer doorway may say more.
    model_config = ConfigDict(extra="ignore")

    state: str = Field(description="OPEN, CLOSED, or NOT_SERVING when the listener should be serving and is not.")
    reason: str | None = Field(default=None, description="Why the listener is not serving, when it is not.")
    host_id: str | None = Field(
        default=None, description="The host whose requests a machine's listener accepts, when it accepts one's."
    )
    answer_key: str | None = Field(
        default=None,
        description="The public half of the key the doorway signs its answers with, as an OpenSSH public key line.",
    )


@pure
def _describe_doorway_down_function() -> str:
    """The POSIX ``sh`` function that prints what a machine says of a doorway that is not running, and ends the command well.

    It reads only states, numbers, clocks and package versions: nothing a
    request carries and nothing of a user's.
    """
    properties = ",".join(_DOORWAY_UNIT_PROPERTIES)
    updater_properties = ",".join(_UPDATER_UNIT_PROPERTIES)
    update_unfinished_file = shlex.quote(str(DOORWAY_UPDATE_UNFINISHED_FILE))
    started_version_file = shlex.quote(str(DOORWAY_STARTED_PACKAGE_VERSION_FILE))
    return "\n".join(
        (
            f"{_DESCRIBE_DOORWAY_DOWN}() {{",
            f"  printf '{ANSWER_PREFIX}{_DOWN_UNIT_ANSWER}=%s\\n' "
            f"\"$(systemctl show {DOORWAY_UNIT_NAME} -p {properties} 2>/dev/null | tr '\\n' ' ')\"",
            f"  printf '{ANSWER_PREFIX}{_DOWN_UPTIME_ANSWER}=%s\\n' \"$(cut -d' ' -f1 /proc/uptime 2>/dev/null)\"",
            f"  printf '{ANSWER_PREFIX}{_DOWN_NOW_ANSWER}=%s\\n' \"$(date +%s)\"",
            f"  printf '{ANSWER_PREFIX}{_DOWN_UPDATER_UNIT_ANSWER}=%s\\n' "
            f"\"$(systemctl show {DOORWAY_UPDATER_UNIT_NAME} -p {updater_properties} 2>/dev/null | tr '\\n' ' ')\"",
            f"  if [ -e {update_unfinished_file} ]; then _dw_unfinished=yes; else _dw_unfinished=no; fi",
            f"  printf '{ANSWER_PREFIX}{_DOWN_UPDATE_UNFINISHED_ANSWER}=%s\\n' \"$_dw_unfinished\"",
            f"  printf '{ANSWER_PREFIX}{_DOWN_UPDATE_STATE_WRITTEN_AT_ANSWER}=%s\\n' "
            f"\"$(find {shlex.quote(str(DOORWAY_UPDATE_STATE_DIRECTORY))} -maxdepth 1 -type f -printf '%T@\\n' 2>/dev/null "
            '| sort -n | tail -n 1)"',
            f"  printf '{ANSWER_PREFIX}{_DOWN_STARTED_VERSION_ANSWER}=%s\\n' "
            f'"$(head -n 1 {started_version_file} 2>/dev/null | head -c 64)"',
            f"  printf '{ANSWER_PREFIX}{_DOWN_INSTALLED_VERSION_ANSWER}=%s\\n' "
            f"\"$(dpkg-query -W -f='${{Version}}' {DOORWAY_PACKAGE_NAME} 2>/dev/null | head -c 64)\"",
            f"  printf '%s\\n' '{OUTCOME_DOORWAY_NOT_RUNNING_MARKER}'",
            "  exit 0",
            "}",
        )
    )


@pure
def _matching_or_none(value: str | None, pattern: re.Pattern[str]) -> str | None:
    return value if value is not None and pattern.fullmatch(value) else None


@pure
def _int_or_none(value: str | None) -> int | None:
    try:
        return None if value is None else int(value)
    except ValueError:
        return None


@pure
def _float_or_none(value: str | None) -> float | None:
    try:
        return None if value is None else float(value)
    except ValueError:
        return None


@pure
def _unit_properties(line: str, names: tuple[str, ...]) -> dict[str, str]:
    """The ``name=value`` pairs of ``systemctl show`` output folded onto one line, for the properties asked for."""
    properties: dict[str, str] = {}
    for pair in line.split():
        name, separator, value = pair.partition("=")
        if separator and name in names:
            properties[name] = value
    return properties


@pure
def _seconds_since_monotonic(timestamp_microseconds: str | None, uptime_seconds: float | None) -> float | None:
    """How long before ``uptime_seconds`` a systemd monotonic timestamp fell, or None for one that never happened (0)."""
    timestamp = _int_or_none(timestamp_microseconds)
    if timestamp is None or timestamp == 0 or uptime_seconds is None:
        return None
    return max(0.0, uptime_seconds - timestamp / _MICROSECONDS_PER_SECOND)


@pure
def parse_doorway_down_snapshot(stdout: str) -> DoorwayDownSnapshot:
    """What a command that ended with :data:`OUTCOME_DOORWAY_NOT_RUNNING_MARKER` said of the doorway, unknown where it said nothing readable."""
    answers: dict[str, str] = {}
    for line in stdout.splitlines():
        if line.startswith(ANSWER_PREFIX):
            name, _, value = line.removeprefix(ANSWER_PREFIX).partition("=")
            answers[name] = value.strip()
    unit = _unit_properties(answers.get(_DOWN_UNIT_ANSWER, ""), _DOORWAY_UNIT_PROPERTIES)
    updater_unit = _unit_properties(answers.get(_DOWN_UPDATER_UNIT_ANSWER, ""), _UPDATER_UNIT_PROPERTIES)
    # The time since boot, from /proc/uptime. systemd's monotonic stamps count CLOCK_MONOTONIC, which leaves out
    # time the machine spent suspended and /proc/uptime does not, so on a machine suspended since boot the ages
    # below come out longer by that time. A server is not suspended; a local VM paused with its laptop can be.
    uptime_seconds = _float_or_none(answers.get(_DOWN_UPTIME_ANSWER))
    now = _float_or_none(answers.get(_DOWN_NOW_ANSWER))
    update_state_written_at = _float_or_none(answers.get(_DOWN_UPDATE_STATE_WRITTEN_AT_ANSWER) or None)
    return DoorwayDownSnapshot(
        active_state=_matching_or_none(unit.get("ActiveState"), _UNIT_STATE_PATTERN),
        sub_state=_matching_or_none(unit.get("SubState"), _UNIT_STATE_PATTERN),
        result=_matching_or_none(unit.get("Result"), _UNIT_STATE_PATTERN),
        main_exit_code=_int_or_none(unit.get("ExecMainCode")),
        main_exit_status=_int_or_none(unit.get("ExecMainStatus")),
        restart_count=_int_or_none(unit.get("NRestarts")),
        seconds_since_inactive=_seconds_since_monotonic(unit.get("InactiveEnterTimestampMonotonic"), uptime_seconds),
        seconds_since_active=_seconds_since_monotonic(unit.get("ActiveEnterTimestampMonotonic"), uptime_seconds),
        updater_active_state=_matching_or_none(updater_unit.get("ActiveState"), _UNIT_STATE_PATTERN),
        updater_result=_matching_or_none(updater_unit.get("Result"), _UNIT_STATE_PATTERN),
        is_update_unfinished={"yes": True, "no": False}.get(answers.get(_DOWN_UPDATE_UNFINISHED_ANSWER, "")),
        seconds_since_update_state_changed=None
        if now is None or update_state_written_at is None
        else max(0.0, now - update_state_written_at),
        started_package_version=_matching_or_none(
            answers.get(_DOWN_STARTED_VERSION_ANSWER) or None, _PACKAGE_VERSION_PATTERN
        ),
        installed_package_version=_matching_or_none(
            answers.get(_DOWN_INSTALLED_VERSION_ANSWER) or None, _PACKAGE_VERSION_PATTERN
        ),
    )


@pure
def doorway_owner_request_command(request: DoorwayOwnerRequest) -> str:
    """The one POSIX ``sh`` command that sends ``request`` to the doorway of the machine it runs on, and prints the answer.

    The answer comes back as three prefixed lines, the content type and the
    body base64-encoded so that neither can be mistaken for a line of the
    command's own, and then the line that says the command ran to its end.
    A doorway that does not answer in time ends the command successfully with
    :data:`OUTCOME_TIMED_OUT_MARKER` as its last line. A doorway whose owner
    socket is not there, or takes no connection, ends it successfully with
    :data:`OUTCOME_DOORWAY_NOT_RUNNING_MARKER` as its last line, after lines
    that say what its unit and its updater were doing. Any other failure of
    ``curl`` ends it with curl's status.
    """
    url = f"{DOORWAY_OWNER_URL_PREFIX.removesuffix(DOORWAY_OWNER_PATH_PREFIX)}{request.path}"
    if request.query:
        url = f"{url}?{request.query}"
    header_arguments = [f"-H {shlex.quote(f'{name}: {value}')}" for name, value in request.headers.items()]
    if request.body and not any(name.lower() == "content-type" for name in request.headers):
        # curl labels data it is given as a form unless it is told the request has no content type.
        header_arguments.append("-H 'Content-Type:'")
    answer_directory = shlex.quote(str(DOORWAY_OWNER_SOCKET_PATH.parent))
    owner_socket = shlex.quote(str(DOORWAY_OWNER_SOCKET_PATH))
    curl = " ".join(
        (
            # A query may hold brackets, which curl would otherwise read as a range of URLs.
            f"curl -sS --globoff --max-time {_CURL_TIMEOUT_SECONDS}",
            f"--unix-socket {shlex.quote(str(DOORWAY_OWNER_SOCKET_PATH))}",
            f"-X {shlex.quote(request.method)}",
            *header_arguments,
            *(("--data-binary @-",) if request.body else ()),
            '-o "$_dw_answer/body"',
            "-w '%{http_code}\\n%{content_type}\\n'",
            shlex.quote(url),
            '> "$_dw_answer/meta"',
        )
    )
    if request.body:
        encoded_body = base64.b64encode(request.body).decode("ascii")
        send = f"base64 -d <<'{_BODY_END_MARKER}' | {curl} || {_ON_CURL_FAILURE}\n{encoded_body}\n{_BODY_END_MARKER}"
    else:
        send = f"{curl} || {_ON_CURL_FAILURE}"
    return "\n".join(
        (
            machine_generation_check(MACHINE_GENERATION_FILE, None),
            f'if [ "$_lk_generation" -ne {DOORWAY_MACHINE_GENERATION} ]; then',
            f"  printf '%s\\n' '{OUTCOME_NO_DOORWAY_MARKER}'",
            "  exit 0",
            "fi",
            _describe_doorway_down_function(),
            # The unit removes the socket's directory whenever the doorway stops, so a missing socket is a
            # doorway that is stopped, restarting, or not listening yet: say why rather than fail at mktemp.
            f"[ -S {owner_socket} ] || {_DESCRIBE_DOORWAY_DOWN}",
            # Beside the socket: a directory only root reads, on a filesystem that does not outlive a boot.
            # A doorway that stops between the check and here takes the directory with it.
            f'_dw_answer="$(mktemp -d {answer_directory}/answer.XXXXXX)" || {{ [ -d {answer_directory} ] || {_DESCRIBE_DOORWAY_DOWN}; exit 1; }}',
            "trap 'rm -rf \"$_dw_answer\"' EXIT",
            send,
            f'printf \'{ANSWER_PREFIX}{_STATUS_ANSWER}=%s\\n\' "$(sed -n 1p "$_dw_answer/meta")"',
            f"printf '{ANSWER_PREFIX}{_CONTENT_TYPE_ANSWER}=%s\\n' "
            "\"$(sed -n 2p \"$_dw_answer/meta\" | tr -d '\\n' | base64 | tr -d '\\n')\"",
            f"printf '{ANSWER_PREFIX}{_BODY_ANSWER}=%s\\n' \"$(base64 < \"$_dw_answer/body\" | tr -d '\\n')\"",
            f"printf '%s\\n' '{OUTCOME_DONE_MARKER}'",
        )
    )


@pure
def parse_doorway_owner_answer(stdout: str) -> DoorwayOwnerResponse:
    """The doorway's answer, from what :func:`doorway_owner_request_command` printed.

    Raises:
        DoorwayOwnerRequestError: when the output is not the three lines the
            command prints.
    """
    answers: dict[str, str] = {}
    for line in stdout.splitlines():
        if line.startswith(ANSWER_PREFIX):
            name, _, value = line.removeprefix(ANSWER_PREFIX).partition("=")
            answers[name] = value
    try:
        status_code = int(answers[_STATUS_ANSWER])
        content_type = base64.b64decode(answers[_CONTENT_TYPE_ANSWER], validate=True).decode("utf-8")
        body = base64.b64decode(answers[_BODY_ANSWER], validate=True)
    except (KeyError, ValueError, binascii.Error) as e:
        raise DoorwayOwnerRequestError(f"the machine's answer could not be read: {e!r}") from e
    return DoorwayOwnerResponse(status_code=status_code, content_type=content_type or None, body=body)


def send_doorway_owner_request(host: OuterHostInterface, request: DoorwayOwnerRequest) -> DoorwayOwnerResponse:
    """Send ``request`` to the owner side of the doorway of the machine ``host`` is, and return its answer.

    The host layer sends a remote command again after a transport failure, so
    the doorway may receive ``request`` twice: an operation reached this way
    has to be idempotent, whatever its method, as each of the five documents
    is.

    Raises:
        MachineNewerError: when the machine's software is of a newer
            generation than this build drives. Nothing was sent.
        MachineHasNoDoorwayError: when the machine runs no doorway. Nothing
            was sent.
        DoorwayOwnerRequestTimeoutError: when the doorway was reached and
            did not answer in the time one remote command gives it.
        DoorwayNotRunningError: when the machine runs the doorway and its
            owner socket was missing or took no connection. Nothing was sent.
        DoorwayOwnerRequestError: when the request does not fit one remote
            command, the machine could not be reached, or its doorway did not
            answer.
    """
    command = doorway_owner_request_command(request)
    command_size = len(command.encode("utf-8"))
    if command_size > MAX_REMOTE_COMMAND_BYTES:
        raise DoorwayOwnerRequestError(
            f"the single command that would carry the request is {command_size} bytes, past the "
            f"{MAX_REMOTE_COMMAND_BYTES} a remote shell accepts"
        )
    try:
        with commands_kept_out_of_logs(SECRET_BEARING_COMMAND_LOG_REASON):
            result = host.execute_idempotent_command(command, timeout_seconds=REMOTE_LATCHKEY_TIMEOUT_SECONDS)
    except COMMAND_TRANSPORT_FAILURES as e:
        raise DoorwayOwnerRequestError(f"the machine {host.get_name()} could not be reached: {e}") from e
    if not result.success:
        reason = summarize_latchkey_failure(result.stderr.strip(), "the command reported no reason")
        raise DoorwayOwnerRequestError(f"the doorway of machine {host.get_name()} did not answer: {reason}")
    if is_machine_newer_outcome(result.stdout):
        raise MachineNewerError(host.get_name())
    lines = result.stdout.strip().splitlines()
    last_line = lines[-1] if lines else ""
    if last_line == OUTCOME_NO_DOORWAY_MARKER:
        raise MachineHasNoDoorwayError(host.get_name())
    if last_line == OUTCOME_DOORWAY_NOT_RUNNING_MARKER:
        raise DoorwayNotRunningError(host.get_name(), parse_doorway_down_snapshot(result.stdout))
    if last_line == OUTCOME_TIMED_OUT_MARKER:
        reason = summarize_latchkey_failure(result.stderr.strip(), "curl reported no reason")
        raise DoorwayOwnerRequestTimeoutError(
            f"the doorway of machine {host.get_name()} did not answer within {_CURL_TIMEOUT_SECONDS}s: {reason}"
        )
    if last_line != OUTCOME_DONE_MARKER:
        raise DoorwayOwnerRequestError(
            f"the command on machine {host.get_name()} finished without reporting an outcome"
        )
    return parse_doorway_owner_answer(result.stdout)


def announce_device_by_operation(host: OuterHostInterface, record: DeviceRecord, host_id: HostId) -> None:
    """Record this computer as connected to ``host_id``'s machine (or refresh the record) with its doorway's operation, in one round trip.

    What :func:`~imbue.mngr_latchkey.remote._machine.announce_device` does
    with a document, for a machine whose doorway names
    :data:`DEVICES_ANNOUNCE_OPERATION`: the same record, written to the same
    place. The record carries this computer's secrets, so the request's body
    is never logged and no failure quotes it or the doorway's answer.

    Raises:
        MachineNewerError: when the machine's software is of a newer
            generation than this build drives. Nothing was sent.
        MachineHasNoDoorwayError: when the machine runs no doorway. Nothing
            was sent.
        DoorwayOwnerRequestError: when the machine could not be reached or
            its doorway did not answer.
        DoorwayOperationNotServedError: when the doorway serves nothing at
            the operation's path.
        MachineTransferError: when the doorway refused or failed the
            operation.
    """
    response = send_doorway_owner_request(
        host,
        DoorwayOwnerRequest(
            method="POST",
            path=_DEVICES_ANNOUNCE_PATH,
            headers={"Content-Type": "application/json"},
            body=record.model_dump_json().encode("utf-8"),
        ),
    )
    if response.status_code >= _FIRST_FAILURE_STATUS_CODE:
        is_not_served = response.status_code == _NOT_SERVED_STATUS_CODE
        raise (DoorwayOperationNotServedError if is_not_served else MachineTransferError)(
            host_id=host_id,
            vps_name=host.get_name(),
            sent=frozenset({SentToMachine.DEVICE_RECORD}),
            expected=frozenset(),
            reason=f"its doorway answered the {DEVICES_ANNOUNCE_OPERATION} operation with status {response.status_code}",
        )


@pure
def parse_signed_listener_status(body: bytes) -> SignedListenerStatus | None:
    """What an answer that holds a ``signed_listener`` member says of the listener, or None when it holds none this build reads.

    Both a doorway's status and its answer to :data:`WEB_ACCESS_OPERATION`
    hold the member.
    """
    try:
        answer = json.loads(body)
    except ValueError:
        return None
    member = answer.get(_SIGNED_LISTENER_MEMBER) if isinstance(answer, dict) else None
    if not isinstance(member, dict):
        return None
    try:
        return SignedListenerStatus.model_validate(member)
    except ValidationError:
        return None


def set_web_access_by_operation(
    host: OuterHostInterface, host_id: HostId, is_open: bool
) -> SignedListenerStatus | None:
    """Open or close the signed listener of ``host_id``'s machine with its doorway's operation, in one round trip.

    An open listener serves the requests the owner of ``host_id`` signed and
    no others, so the request names the host. The doorway keeps what it was
    told, so the request may be delivered twice, and again after the machine
    restarts, without harm. Returns the listener as the doorway then
    describes it, or None when its answer does not say.

    Raises:
        MachineNewerError: when the machine's software is of a newer
            generation than this build drives. Nothing was sent.
        MachineHasNoDoorwayError: when the machine runs no doorway. Nothing
            was sent.
        DoorwayOwnerRequestError: when the machine could not be reached or
            its doorway did not answer.
        DoorwayOperationNotServedError: when the doorway serves nothing at
            the operation's path.
        MachineTransferError: when the doorway refused or failed the
            operation.
    """
    response = send_doorway_owner_request(
        host,
        DoorwayOwnerRequest(
            method="POST",
            path=WEB_ACCESS_PATH,
            headers={"Content-Type": "application/json"},
            body=json.dumps({"is_open": is_open, "host_id": str(host_id)}).encode("utf-8"),
        ),
    )
    if response.status_code >= _FIRST_FAILURE_STATUS_CODE:
        is_not_served = response.status_code == _NOT_SERVED_STATUS_CODE
        raise (DoorwayOperationNotServedError if is_not_served else MachineTransferError)(
            host_id=host_id,
            vps_name=host.get_name(),
            sent=frozenset({SentToMachine.WEB_ACCESS}),
            expected=frozenset(),
            reason=f"its doorway answered the {WEB_ACCESS_OPERATION} operation with status {response.status_code}",
        )
    status = parse_signed_listener_status(response.body)
    if status is None:
        logger.warning(
            "The doorway of machine {} took the {} operation and did not say what its signed listener is",
            host.get_name(),
            WEB_ACCESS_OPERATION,
        )
    return status
