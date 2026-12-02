import base64
import json
import os
import stat
import subprocess
from pathlib import Path
from typing import cast

import pytest
from pydantic import ConfigDict
from pydantic import Field
from pydantic import SecretStr

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.mngr.errors import HostConnectionError
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.primitives import HostId
from imbue.mngr.utils.testing import capture_loguru
from imbue.mngr_latchkey.baseline_permissions import AGENT_BASELINE_PERMISSIONS
from imbue.mngr_latchkey.core import PERMISSIONS_CONFIG_FILENAME
from imbue.mngr_latchkey.devices import DesktopDeviceId
from imbue.mngr_latchkey.devices import DeviceRecord
from imbue.mngr_latchkey.discovery import is_transient_remote_wiring_error
from imbue.mngr_latchkey.primitives import MachinePolicyFingerprint
from imbue.mngr_latchkey.primitives import PermissionsFormatVersion
from imbue.mngr_latchkey.remote._machine import DOORWAY_MACHINE_GENERATION
from imbue.mngr_latchkey.remote._machine import MACHINE_GENERATION
from imbue.mngr_latchkey.remote._machine import MACHINE_GENERATION_FILE
from imbue.mngr_latchkey.remote._machine import OUTCOME_DONE_MARKER
from imbue.mngr_latchkey.remote._machine import OUTCOME_FAILED_MARKER
from imbue.mngr_latchkey.remote._machine import OUTCOME_MACHINE_NEWER_MARKER
from imbue.mngr_latchkey.remote._machine import OUTCOME_POLICY_CHANGED_MARKER
from imbue.mngr_latchkey.remote._machine import RemoteCredentialClear
from imbue.mngr_latchkey.remote._machine import RemoteCredentialMerge
from imbue.mngr_latchkey.remote._machine import RemoteStateRequest
from imbue.mngr_latchkey.remote._machine import RemoteStateUpdate
from imbue.mngr_latchkey.remote._machine import RemoteTunnelTarget
from imbue.mngr_latchkey.remote._machine import _EXPECTED_PART_BY_QUERY_ENTRY
from imbue.mngr_latchkey.remote._machine import _SENT_PART_BY_ENTRY
from imbue.mngr_latchkey.remote._machine import _announcement_document
from imbue.mngr_latchkey.remote._machine import _parse_answers
from imbue.mngr_latchkey.remote._machine import _remote_command
from imbue.mngr_latchkey.remote._machine import _request_document
from imbue.mngr_latchkey.remote._machine import _update_document
from imbue.mngr_latchkey.remote._machine import announce_device
from imbue.mngr_latchkey.remote._machine import apply_remote_state
from imbue.mngr_latchkey.remote._machine import document_text
from imbue.mngr_latchkey.remote._machine import forget_permission_request
from imbue.mngr_latchkey.remote._machine import machine_generation_check
from imbue.mngr_latchkey.remote._machine import machine_generation_requirement
from imbue.mngr_latchkey.remote._machine import machine_generation_write_command
from imbue.mngr_latchkey.remote._machine import read_filed_permission_requests
from imbue.mngr_latchkey.remote._machine import read_remote_state
from imbue.mngr_latchkey.remote._machine_policy import project_policy_for_machine
from imbue.mngr_latchkey.remote.errors import MachineNewerError
from imbue.mngr_latchkey.remote.errors import MachinePolicyChangedError
from imbue.mngr_latchkey.remote.errors import MachineTransferError
from imbue.mngr_latchkey.remote.errors import ReceivedFromMachine
from imbue.mngr_latchkey.remote.errors import RemoteGatewayError
from imbue.mngr_latchkey.remote.errors import SentToMachine
from imbue.mngr_latchkey.remote.errors import is_caused_by_newer_machine
from imbue.mngr_latchkey.remote.mock_outer_host_test import UnreachableVps
from imbue.mngr_latchkey.remote.mock_outer_host_test import answering_vps
from imbue.mngr_latchkey.remote.mock_outer_host_test import as_vps
from imbue.mngr_latchkey.remote.mock_outer_host_test import fake_vps
from imbue.mngr_latchkey.store import DESKTOP_EGRESS_RULES_FILENAME
from imbue.mngr_latchkey.store import PERMISSIONS_FORMAT_VERSION_FILENAME
from imbue.mngr_latchkey.store import dump_permissions_text

_HOST_ID = HostId.generate()

# What every read-state answers with, whatever its request asks for beyond it.
_EVERY_READ_ANSWERS = frozenset(
    {
        ReceivedFromMachine.ENCRYPTION_KEY,
        ReceivedFromMachine.LISTEN_PASSWORD,
        ReceivedFromMachine.CONFIG,
        ReceivedFromMachine.PERMISSIONS,
        ReceivedFromMachine.PERMISSIONS_FORMAT_VERSION,
        ReceivedFromMachine.DESKTOP_EGRESS_RULES,
    }
)


def test_an_update_document_carries_only_what_the_update_sets() -> None:
    document = _update_document(
        RemoteStateUpdate(
            encryption_key=SecretStr("key-2213"),
            permissions_json='{"rules": []}',
            is_gateway_restarted=True,
        )
    )

    assert document == {
        "encryption_key": b"key-2213",
        "permissions_json": b'{"rules":[]}',
        "restart_gateway": b"1",
    }


def test_an_update_document_carries_the_policy_as_the_machine_is_to_hold_it() -> None:
    """The projection is applied as the document is built, so no caller of a push has to remember it."""
    policy = dump_permissions_text(AGENT_BASELINE_PERMISSIONS)

    document = _update_document(RemoteStateUpdate(permissions_json=policy))

    assert document == {"permissions_json": project_policy_for_machine(policy).encode("utf-8")}
    assert document["permissions_json"] != policy.encode("utf-8")


def test_an_update_document_spells_the_whole_service_as_no_account_entry() -> None:
    """The empty account means "the whole service", which the script reads as the entry being absent."""
    merge = RemoteCredentialMerge(service_name="slack", account="", bundle=b"store", data_format_version="2")

    document = _update_document(RemoteStateUpdate(credential_merge=merge))

    assert document == {
        "credential_bundle": b"store",
        "credential_data_format_version": b"2",
        "credential_service": b"slack",
    }


def test_an_update_document_names_the_tunnel_target() -> None:
    host_id = HostId.generate()

    document = _update_document(
        RemoteStateUpdate(tunnel=RemoteTunnelTarget(host_id=host_id, ssh_user="root", ssh_port=2222))
    )

    assert document == {
        "tunnel_host_id": str(host_id).encode("utf-8"),
        "tunnel_ssh_user": b"root",
        "tunnel_ssh_port": b"2222",
    }


def test_an_announcement_document_names_the_record_by_the_device_id() -> None:
    record = DeviceRecord(
        device_id=DesktopDeviceId("desktop-9021"),
        hostname="laptop",
        port=41988,
        gateway_password="pw-9021",
        permissions_override="jwt-9021",
    )

    assert _announcement_document(record) == {
        "device_id": b"desktop-9021",
        "device_record_json": record.model_dump_json().encode("utf-8"),
    }


def test_a_request_document_carries_only_what_the_request_sets() -> None:
    assert _request_document(RemoteStateRequest()) == {}
    assert _request_document(RemoteStateRequest(is_credential_store_included=True)) == {
        "include_credential_store": b"1"
    }


def test_the_command_hands_the_document_to_the_machines_software_as_a_quoted_heredoc() -> None:
    """One command string: the generation check, the doorway or the script by generation, then the entries as base64 lines the shell never expands."""
    command = _remote_command("apply-state", {"permissions_json": b'{"rules": []}', "restart_gateway": b"1"})

    assert command.splitlines() == [
        *machine_generation_check(MACHINE_GENERATION_FILE, None).splitlines(),
        'if [ "$_lk_generation" -eq 2 ]; then',
        "  curl -sS --max-time 55 --unix-socket /run/imbue-doorway/owner.sock -X POST "
        "-H 'Content-Type: text/plain' --data-binary @- http://doorway/doorway/v1/legacy/apply-state",
        "else",
        "  mngr-latchkey apply-state",
        "fi <<'MNGR_LATCHKEY_DOCUMENT_END'",
        "permissions_json " + base64.b64encode(b'{"rules": []}').decode("ascii"),
        "restart_gateway MQ==",
        "MNGR_LATCHKEY_DOCUMENT_END",
    ]


def test_the_command_of_an_empty_document_carries_no_blank_line() -> None:
    command = _remote_command("list-requests", {})

    assert command.splitlines()[-2:] == ["fi <<'MNGR_LATCHKEY_DOCUMENT_END'", "MNGR_LATCHKEY_DOCUMENT_END"]


_RAN_AS_DOORWAY = "RAN-AS-DOORWAY-5520"
_RAN_AS_PACKAGE = "RAN-AS-PACKAGE-5521"


def _run_machine_command_on_a_machine_of(tmp_path: Path, generation_content: str | None) -> str:
    """Run a machine command where ``curl`` and ``mngr-latchkey`` each say they ran and print the document they were handed."""
    generation_file = tmp_path / "generation"
    if generation_content is not None:
        generation_file.write_text(generation_content)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, marker in (("curl", _RAN_AS_DOORWAY), ("mngr-latchkey", _RAN_AS_PACKAGE)):
        program = bin_dir / name
        program.write_text(f"#!/bin/sh\nprintf '%s %s\\n' {marker} \"$*\"\ncat\n")
        program.chmod(0o755)
    command = _remote_command("read-state", {"include_credential_store": b"1"}).replace(
        str(MACHINE_GENERATION_FILE), str(generation_file)
    )
    result = subprocess.run(
        ["sh", "-c", command],
        env={"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=30.0,
        check=True,
    )
    return result.stdout


@pytest.mark.parametrize("generation_content", [None, "1\n", "damaged\n"])
def test_the_command_hands_the_document_to_the_package_on_a_machine_of_generation_1(
    tmp_path: Path, generation_content: str | None
) -> None:
    output = _run_machine_command_on_a_machine_of(tmp_path, generation_content)

    assert output.splitlines() == [f"{_RAN_AS_PACKAGE} read-state", "include_credential_store MQ=="]


def test_the_command_hands_the_document_to_the_doorway_on_a_machine_of_generation_2(tmp_path: Path) -> None:
    output = _run_machine_command_on_a_machine_of(tmp_path, "2\n")

    assert output.splitlines() == [
        f"{_RAN_AS_DOORWAY} -sS --max-time 55 --unix-socket /run/imbue-doorway/owner.sock -X POST "
        "-H Content-Type: text/plain --data-binary @- http://doorway/doorway/v1/legacy/read-state",
        "include_credential_store MQ==",
    ]


def test_the_command_hands_the_document_to_nothing_on_a_machine_of_a_newer_generation(tmp_path: Path) -> None:
    output = _run_machine_command_on_a_machine_of(tmp_path, "3\n")

    assert output.splitlines() == [OUTCOME_MACHINE_NEWER_MARKER]


def _answer(name: str, value: bytes) -> str:
    return f"MNGR_LATCHKEY_{name}={base64.b64encode(value).decode('ascii')}"


def _read_stdout(*extra_lines: str, has_credential_store: bool = False) -> str:
    """What a read prints: the answers every read gives, ``extra_lines`` among them, and the outcome marker."""
    return "\n".join(
        (
            _answer("PACKAGE_VERSION", b"1"),
            _answer("HOME", b"/root"),
            _answer("HAS_CREDENTIAL_STORE", b"1" if has_credential_store else b"0"),
            _answer("HAS_CONTAINER_TUNNEL_KEY", b"0"),
            *extra_lines,
            OUTCOME_DONE_MARKER,
        )
    )


def test_a_read_that_answers_without_what_every_read_gives_is_an_error(tmp_path: Path) -> None:
    outer = answering_vps(tmp_path, "\n".join((_answer("PACKAGE_VERSION", b"1"), OUTCOME_DONE_MARKER)))

    with pytest.raises(MachineTransferError, match="answered without"):
        read_remote_state(outer, RemoteStateRequest(), _HOST_ID)


def test_a_read_whose_answer_is_not_base64_is_an_error(tmp_path: Path) -> None:
    outer = answering_vps(tmp_path, "\n".join(("MNGR_LATCHKEY_HOME=not base64!", OUTCOME_DONE_MARKER)))

    with pytest.raises(MachineTransferError, match="HOME answer is not the base64"):
        read_remote_state(outer, RemoteStateRequest(), _HOST_ID)


def test_a_read_whose_answer_is_not_utf8_text_is_an_error(tmp_path: Path) -> None:
    """A file on the machine that is not text (a corrupt permissions.json) is reported, not raised through."""
    outer = answering_vps(tmp_path, _read_stdout(_answer("PERMISSIONS_JSON", b"\xff\xfe not text")))

    with pytest.raises(MachineTransferError, match="not the UTF-8 text"):
        read_remote_state(outer, RemoteStateRequest(), _HOST_ID)


def test_a_read_that_returns_a_store_without_its_stamp_is_an_error(tmp_path: Path) -> None:
    outer = answering_vps(tmp_path, _read_stdout(_answer("CREDENTIALS", b"store"), has_credential_store=True))

    with pytest.raises(MachineTransferError, match="without the format stamp"):
        read_remote_state(outer, RemoteStateRequest(), _HOST_ID)


@pytest.mark.parametrize(
    ("extra_hosts_answer", "expected_error"),
    [(b"not json", "not the JSON docker prints"), (b"[1, 2]", "not the list of strings docker prints")],
)
def test_a_read_whose_container_extra_hosts_are_not_what_docker_prints_is_an_error(
    tmp_path: Path, extra_hosts_answer: bytes, expected_error: str
) -> None:
    outer = answering_vps(tmp_path, _read_stdout(_answer("CONTAINER_EXTRA_HOSTS", extra_hosts_answer)))

    with pytest.raises(MachineTransferError, match=expected_error):
        read_remote_state(outer, RemoteStateRequest(container_host_id=HostId.generate()), _HOST_ID)


def test_a_read_that_did_not_run_to_its_end_is_an_error(tmp_path: Path) -> None:
    outer = answering_vps(tmp_path, "\n".join(("npm WARN something", _answer("PACKAGE_VERSION", b"1"))))

    with pytest.raises(MachineTransferError, match="without reporting an outcome") as raised:
        read_remote_state(outer, RemoteStateRequest(), _HOST_ID)

    assert "'npm WARN something'" in str(raised.value)


def test_a_failed_reads_error_message_carries_none_of_the_machines_answers(tmp_path: Path) -> None:
    """The answers a read printed before it failed are the machine's secrets, so the error must not quote them."""
    answers = "\n".join((_answer("PACKAGE_VERSION", b"1"), _answer("ENCRYPTION_KEY", b"machine-key-5518")))
    failed = answering_vps(tmp_path, answers, success=False)
    died = answering_vps(tmp_path, answers)

    with pytest.raises(MachineTransferError, match="reported no reason") as failure:
        read_remote_state(failed, RemoteStateRequest(), _HOST_ID)
    with pytest.raises(MachineTransferError, match="last output line: ''") as death:
        read_remote_state(died, RemoteStateRequest(), _HOST_ID)

    encoded_key = base64.b64encode(b"machine-key-5518").decode("ascii")
    assert encoded_key not in str(failure.value)
    assert encoded_key not in str(death.value)


def test_what_a_successful_command_said_on_stderr_reaches_the_debug_log(tmp_path: Path) -> None:
    """A warning a latchkey invocation printed while the script still ran to its end lands only on stderr."""
    canned_stdout = _read_stdout(has_credential_store=True)
    talkative = answering_vps(tmp_path, canned_stdout, stderr="Error: node: not found\n")
    quiet = answering_vps(tmp_path, canned_stdout)

    with capture_loguru("DEBUG") as talkative_log:
        read_remote_state(talkative, RemoteStateRequest(), _HOST_ID)
    with capture_loguru("DEBUG") as quiet_log:
        read_remote_state(quiet, RemoteStateRequest(), _HOST_ID)

    assert "Error: node: not found" in talkative_log.getvalue()
    assert "said on stderr" not in quiet_log.getvalue()


def test_a_read_ignores_what_the_machine_prints_between_its_answers(tmp_path: Path) -> None:
    """Anything else the script runs writes to the same stdout."""
    outer = answering_vps(
        tmp_path,
        "\n".join(
            (
                "npm WARN something",
                _answer("PACKAGE_VERSION", b"0.1.6+abc"),
                _answer("HOME", b"/root"),
                "{}",
                _answer("HAS_CREDENTIAL_STORE", b"0"),
                _answer("HAS_CONTAINER_TUNNEL_KEY", b"0"),
                _answer("ENCRYPTION_KEY", b""),
                OUTCOME_DONE_MARKER,
            )
        ),
    )

    state = read_remote_state(outer, RemoteStateRequest(), _HOST_ID)

    assert state.package_version == "0.1.6+abc"
    assert state.home == Path("/root")
    # An empty secret file reads as no secret, the way the mirror reads one.
    assert state.encryption_key is None


def test_an_update_document_carries_the_data_format_version_as_decimal_text() -> None:
    document = _update_document(
        RemoteStateUpdate(permissions_json='{"rules": []}', permissions_format_version=PermissionsFormatVersion(2))
    )

    assert document == {"permissions_json": b'{"rules":[]}', "permissions_format_version": b"2"}


def test_a_read_of_a_machine_never_stamped_reads_as_format_version_zero(tmp_path: Path) -> None:
    outer = answering_vps(tmp_path, _read_stdout())

    state = read_remote_state(outer, RemoteStateRequest(), _HOST_ID)

    assert state.permissions_format_version == 0


def test_a_read_answers_the_format_version_the_machine_is_stamped_with(tmp_path: Path) -> None:
    outer = answering_vps(tmp_path, _read_stdout(_answer("PERMISSIONS_FORMAT_VERSION", b"3\n")))

    state = read_remote_state(outer, RemoteStateRequest(), _HOST_ID)

    assert state.permissions_format_version == 3


@pytest.mark.parametrize("stamp", [b"two", b"-1", b""])
def test_a_read_whose_format_version_is_not_a_non_negative_integer_is_an_error(tmp_path: Path, stamp: bytes) -> None:
    outer = answering_vps(tmp_path, _read_stdout(_answer("PERMISSIONS_FORMAT_VERSION", stamp)))

    with pytest.raises(MachineTransferError, match="permissions format version is not the non-negative integer"):
        read_remote_state(outer, RemoteStateRequest(), _HOST_ID)


def _failing(tmp_path: Path) -> OuterHostInterface:
    """A machine that fails every command it runs, without saying why."""
    return answering_vps(tmp_path, "", success=False)


def test_a_failed_apply_names_what_it_was_sending(tmp_path: Path) -> None:
    """The parts come from the update itself, so no caller describes what it was pushing."""
    update = RemoteStateUpdate(
        permissions_json='{"rules": []}', permissions_format_version=PermissionsFormatVersion(2)
    )

    with pytest.raises(MachineTransferError) as raised:
        apply_remote_state(_failing(tmp_path), update, _HOST_ID)

    assert raised.value.sent == {SentToMachine.PERMISSIONS, SentToMachine.PERMISSIONS_FORMAT_VERSION}
    assert raised.value.expected == frozenset()
    assert raised.value.host_id == _HOST_ID


def test_a_failed_read_names_what_it_expected_back(tmp_path: Path) -> None:
    """What a request asks for beyond the answers every read gives is named with them."""
    request = RemoteStateRequest(is_credential_store_included=True, container_host_id=HostId.generate())

    with pytest.raises(MachineTransferError) as raised:
        read_remote_state(_failing(tmp_path), request, _HOST_ID)

    assert raised.value.sent == frozenset()
    assert raised.value.expected == _EVERY_READ_ANSWERS | {
        ReceivedFromMachine.CREDENTIAL_STORE,
        ReceivedFromMachine.CONTAINER_EXTRA_HOSTS,
    }


def test_a_read_whose_answers_cannot_be_read_names_what_it_expected_back(tmp_path: Path) -> None:
    """A read that came back unreadable failed to bring back what it was for, the same as one that never ran."""
    outer = answering_vps(tmp_path, "\n".join(("MNGR_LATCHKEY_HOME=not base64!", OUTCOME_DONE_MARKER)))

    with pytest.raises(MachineTransferError) as raised:
        read_remote_state(outer, RemoteStateRequest(), _HOST_ID)

    assert raised.value.sent == frozenset()
    assert raised.value.expected == _EVERY_READ_ANSWERS


def test_every_entry_an_update_can_send_belongs_to_a_named_part(tmp_path: Path) -> None:
    """An update setting every field sends every part an apply can carry, and nothing a side command sends."""
    update = RemoteStateUpdate(
        encryption_key=SecretStr("key-4410"),
        listen_password="password-4412",
        config_json="{}",
        credential_merge=RemoteCredentialMerge(
            service_name="slack", account="a@example.com", bundle=b"store", data_format_version="2"
        ),
        credential_clear=RemoteCredentialClear(service_name="github", account="b@example.com"),
        desktop_egress_rules_json="{}",
        permissions_json='{"rules": []}',
        permissions_format_version=PermissionsFormatVersion(2),
        gateway_listen_host="172.17.0.1",
        tunnel=RemoteTunnelTarget(host_id=HostId.generate(), ssh_user="root", ssh_port=2222),
        is_credential_store_abandoned=True,
        is_gateway_restarted=True,
        expected_policy_fingerprint=MachinePolicyFingerprint("fingerprint-4416"),
    )

    with pytest.raises(MachineTransferError) as raised:
        apply_remote_state(_failing(tmp_path), update, _HOST_ID)

    assert raised.value.sent == set(SentToMachine) - {
        SentToMachine.DEVICE_RECORD,
        SentToMachine.PERMISSION_REQUEST_WITHDRAWAL,
        SentToMachine.WEB_ACCESS,
    }


def test_the_side_commands_name_what_they_carry(tmp_path: Path) -> None:
    """Announcing this computer and withdrawing a request send; listing the requests reads."""
    record = DeviceRecord(
        device_id=DesktopDeviceId("desktop-6620"),
        hostname="laptop",
        port=41988,
        gateway_password="pw-6620",
        permissions_override="jwt-6620",
    )

    with pytest.raises(MachineTransferError) as announced:
        announce_device(_failing(tmp_path), record, _HOST_ID)
    with pytest.raises(MachineTransferError) as forgotten:
        forget_permission_request(_failing(tmp_path), "request-6621", _HOST_ID)
    with pytest.raises(MachineTransferError) as listed:
        read_filed_permission_requests(_failing(tmp_path), _HOST_ID)

    assert (announced.value.sent, announced.value.expected) == ({SentToMachine.DEVICE_RECORD}, frozenset())
    assert (forgotten.value.sent, forgotten.value.expected) == (
        {SentToMachine.PERMISSION_REQUEST_WITHDRAWAL},
        frozenset(),
    )
    assert (listed.value.sent, listed.value.expected) == (
        frozenset(),
        {ReceivedFromMachine.FILED_PERMISSION_REQUESTS},
    )


def test_a_connection_that_fails_is_reported_as_the_command_it_interrupted(tmp_path: Path) -> None:
    """The first command a machine runs opens its SSH connection, so a connect that fails fails that command.

    The connection's own error stays the cause, so a check that walks the
    chain -- whether discovery should retry, say -- still sees it.
    """
    reset = HostConnectionError("the connection was reset")
    outer = cast(OuterHostInterface, UnreachableVps(root=tmp_path / "vps", error=reset))

    with pytest.raises(MachineTransferError) as raised:
        apply_remote_state(outer, RemoteStateUpdate(permissions_json='{"rules": []}'), _HOST_ID)

    assert raised.value.__cause__ is reset
    assert raised.value.sent == {SentToMachine.PERMISSIONS}
    assert is_transient_remote_wiring_error(raised.value)


def test_a_failed_commands_message_names_its_parts_the_vps_and_the_host(tmp_path: Path) -> None:
    host_id = HostId.generate()

    with pytest.raises(MachineTransferError) as raised:
        apply_remote_state(
            _failing(tmp_path),
            RemoteStateUpdate(permissions_json='{"rules": []}', desktop_egress_rules_json="{}"),
            host_id,
        )

    assert str(raised.value) == (
        f"Failed to send DESKTOP_EGRESS_RULES, PERMISSIONS to VPS vps-test for host {host_id}: "
        "the command reported no reason"
    )


# The generation check.

_PROCEEDED = "PROCEEDED-7742"


def _run_generation_check(generation_file: Path) -> subprocess.CompletedProcess[str]:
    """Run the check ahead of a command that prints a marker, as every machine command carries it."""
    script = machine_generation_check(generation_file, None) + f"\nprintf '%s\\n' {_PROCEEDED}\n"
    return subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=30.0)


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(None, id="absent"),
        pytest.param("", id="empty"),
        pytest.param("\n", id="blank"),
        pytest.param("two\n", id="not-a-number"),
        pytest.param("2 \n", id="number-with-trailing-text"),
        pytest.param("-2\n", id="negative"),
        pytest.param("1\n", id="the-package"),
        pytest.param("2\n", id="the-doorway"),
        pytest.param("0\n", id="older"),
    ],
)
def test_the_generation_check_lets_a_command_proceed_on_a_machine_of_a_generation_this_build_drives(
    tmp_path: Path, content: str | None
) -> None:
    """An absent or damaged generation file reads as generation 1, so only a whole number above the newest this build drives stops a command."""
    generation_file = tmp_path / "generation"
    if content is not None:
        generation_file.write_text(content)

    result = _run_generation_check(generation_file)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [_PROCEEDED]


@pytest.mark.parametrize("content", ["3\n", "3", "17\n"])
def test_the_generation_check_stops_a_command_on_a_newer_machine(tmp_path: Path, content: str) -> None:
    generation_file = tmp_path / "generation"
    generation_file.write_text(content)

    result = _run_generation_check(generation_file)

    # Successful, so the caller reads the outcome rather than a failure it would retry.
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [OUTCOME_MACHINE_NEWER_MARKER]


def test_the_generation_check_runs_its_cleanup_only_on_a_newer_machine(tmp_path: Path) -> None:
    generation_file = tmp_path / "generation"
    leftover = tmp_path / "upload.deb"
    script = machine_generation_check(generation_file, f"rm -f '{leftover}'")

    leftover.write_text("uploaded")
    subprocess.run(["sh", "-c", script], check=True, timeout=30.0)
    is_kept_on_this_generation = leftover.exists()
    generation_file.write_text("3\n")
    subprocess.run(["sh", "-c", script], check=True, timeout=30.0)

    assert is_kept_on_this_generation
    assert not leftover.exists()


@pytest.mark.parametrize(
    "subcommand", ["read-state", "apply-state", "announce-device", "list-requests", "forget-request"]
)
def test_every_machine_command_carries_the_generation_check_ahead_of_it(subcommand: str) -> None:
    command = _remote_command(subcommand, {})

    check = machine_generation_check(MACHINE_GENERATION_FILE, None)
    assert command.startswith(check + "\n")
    assert command.index(check) < command.index(f"mngr-latchkey {subcommand}")


def test_an_update_hands_the_machine_the_fingerprint_of_the_policy_it_was_made_from() -> None:
    document = _update_document(
        RemoteStateUpdate(
            permissions_json='{"rules": []}', expected_policy_fingerprint=MachinePolicyFingerprint("fingerprint-7719")
        )
    )

    assert document["expected_policy_fingerprint"] == b"fingerprint-7719"
    assert "expected_policy_fingerprint" not in _update_document(RemoteStateUpdate(permissions_json='{"rules": []}'))


def test_an_update_raises_policy_changed_when_the_machine_reports_it_holds_another_policy(tmp_path: Path) -> None:
    outer = answering_vps(tmp_path, f"{OUTCOME_POLICY_CHANGED_MARKER}\n")

    with pytest.raises(MachinePolicyChangedError, match="holds another policy") as raised:
        apply_remote_state(
            outer,
            RemoteStateUpdate(
                permissions_json='{"rules": []}',
                expected_policy_fingerprint=MachinePolicyFingerprint("fingerprint-7719"),
            ),
            _HOST_ID,
        )

    assert raised.value.host_id == _HOST_ID


def test_an_update_answers_with_the_fingerprint_of_the_policy_the_machine_then_holds(tmp_path: Path) -> None:
    outer = answering_vps(
        tmp_path, "\n".join((_answer("POLICY_FINGERPRINT", b"fingerprint-2208"), OUTCOME_DONE_MARKER))
    )

    fingerprint = apply_remote_state(outer, RemoteStateUpdate(permissions_json='{"rules": []}'), _HOST_ID)

    assert fingerprint == MachinePolicyFingerprint("fingerprint-2208")


def test_a_machine_whose_package_gives_no_fingerprint_is_read_and_updated_without_one(tmp_path: Path) -> None:
    """Such a package would not check a fingerprint either, so there is none to hand back to it."""
    updated = answering_vps(tmp_path, f"{OUTCOME_DONE_MARKER}\n")
    read = answering_vps(tmp_path, _read_stdout())

    assert apply_remote_state(updated, RemoteStateUpdate(permissions_json='{"rules": []}'), _HOST_ID) is None
    assert read_remote_state(read, RemoteStateRequest(), _HOST_ID).policy_fingerprint is None


def test_a_read_answers_the_operations_the_machine_names(tmp_path: Path) -> None:
    names = ["snapshot", "credentials.add", "devices.announce"]
    outer = answering_vps(tmp_path, _read_stdout(_answer("OPERATIONS", json.dumps(names).encode("utf-8"))))

    assert read_remote_state(outer, RemoteStateRequest(), _HOST_ID).operations == frozenset(names)


def test_a_read_of_a_machine_that_names_no_operation_reads_as_naming_none(tmp_path: Path) -> None:
    """The package's own read prints no such line, and neither does a doorway from before the operations."""
    answered_without_the_line = answering_vps(tmp_path, _read_stdout())
    package = fake_vps(tmp_path)

    assert read_remote_state(answered_without_the_line, RemoteStateRequest(), _HOST_ID).operations == frozenset()
    assert read_remote_state(package, RemoteStateRequest(), _HOST_ID).operations == frozenset()


@pytest.mark.parametrize(
    ("operations_answer", "expected_error"),
    [
        (b"not json", "not the JSON list"),
        (b'{"snapshot": true}', "not the list of names"),
        (b'["snapshot", 7]', "not the list of names"),
        (b'"snapshot"', "not the list of names"),
    ],
)
def test_a_read_whose_operations_are_not_a_list_of_names_is_an_error(
    tmp_path: Path, operations_answer: bytes, expected_error: str
) -> None:
    outer = answering_vps(tmp_path, _read_stdout(_answer("OPERATIONS", operations_answer)))

    with pytest.raises(MachineTransferError, match=expected_error):
        read_remote_state(outer, RemoteStateRequest(), _HOST_ID)


def test_a_machine_command_raises_machine_newer_when_the_machine_reports_a_newer_generation(tmp_path: Path) -> None:
    outer = answering_vps(tmp_path, f"{OUTCOME_MACHINE_NEWER_MARKER}\n")

    with pytest.raises(MachineNewerError, match="newer version of mngr"):
        read_remote_state(outer, RemoteStateRequest(), HostId.generate())


def test_no_machine_command_runs_on_a_machine_of_a_newer_generation(tmp_path: Path) -> None:
    """Each of the five commands stops at the check: the machine's own scripts never start."""
    outer = fake_vps(tmp_path)
    vps = as_vps(outer)
    vps.hold_generation("3\n")
    host_id = HostId.generate()
    record = DeviceRecord(
        device_id=DesktopDeviceId("desktop-9031"),
        hostname="laptop.example",
        port=41988,
        gateway_password="desktop-password",
        permissions_override="desktop-override-jwt",
    )

    with pytest.raises(MachineNewerError):
        read_remote_state(outer, RemoteStateRequest(), host_id)
    with pytest.raises(MachineNewerError):
        apply_remote_state(outer, RemoteStateUpdate(permissions_json='{"rules": []}'), host_id)
    with pytest.raises(MachineNewerError):
        announce_device(outer, record, host_id)
    with pytest.raises(MachineNewerError):
        read_filed_permission_requests(outer, host_id)
    with pytest.raises(MachineNewerError):
        forget_permission_request(outer, "request-5521", host_id)

    assert len(vps.recorded) == 5
    # Nothing a script would have left: no record of this desktop, no policy, no scratch space.
    assert vps.device_records() == {}
    assert not (vps.latchkey_dir / "permissions.json").exists()
    assert vps.runtime_dir_entries() == []


def test_a_newer_machine_is_recognized_under_the_errors_it_caused() -> None:
    newer = MachineNewerError("vps-test")
    try:
        try:
            raise newer
        except MachineNewerError as e:
            raise RemoteGatewayError("Could not read the machine") from e
    except RemoteGatewayError as wrapped:
        assert is_caused_by_newer_machine(wrapped)
    assert is_caused_by_newer_machine(newer)
    assert not is_caused_by_newer_machine(RemoteGatewayError("the machine said no"))


def test_a_machine_command_raises_with_the_reason_a_doorway_gave_for_failing_a_document(tmp_path: Path) -> None:
    """A doorway answers a document it could not apply in the answer itself, which is a failed command to the sender."""
    outer = answering_vps(
        tmp_path,
        f"Error: refusing a permissions format version that is not an integer: two\n{OUTCOME_FAILED_MARKER}\n",
    )

    with pytest.raises(MachineTransferError) as raised:
        apply_remote_state(outer, RemoteStateUpdate(permissions_json='{"rules": []}'), HostId.generate())

    assert "refusing a permissions format version that is not an integer: two" in str(raised.value)
    assert not is_caused_by_newer_machine(raised.value)


def test_a_machine_command_that_a_doorway_failed_without_a_reason_says_so(tmp_path: Path) -> None:
    outer = answering_vps(tmp_path, f"{OUTCOME_FAILED_MARKER}\n")

    with pytest.raises(MachineTransferError, match="the machine reported no reason"):
        read_remote_state(outer, RemoteStateRequest(), HostId.generate())


# A command that is for one generation alone.


def _run_generation_requirement(
    generation_file: Path, required_generation: int, command_before_exit: str | None
) -> subprocess.CompletedProcess[str]:
    script = "\n".join(
        (
            machine_generation_check(generation_file, None),
            machine_generation_requirement(required_generation, command_before_exit),
            f"printf '%s\\n' {_PROCEEDED}",
        )
    )
    return subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=30.0)


@pytest.mark.parametrize(
    ("content", "required_generation"),
    [(None, MACHINE_GENERATION), ("1\n", MACHINE_GENERATION), ("2\n", DOORWAY_MACHINE_GENERATION)],
)
def test_the_generation_requirement_lets_a_command_proceed_on_a_machine_of_its_generation(
    tmp_path: Path, content: str | None, required_generation: int
) -> None:
    generation_file = tmp_path / "generation"
    if content is not None:
        generation_file.write_text(content)

    result = _run_generation_requirement(generation_file, required_generation, None)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [_PROCEEDED]


@pytest.mark.parametrize(
    ("content", "required_generation"), [("2\n", MACHINE_GENERATION), ("1\n", DOORWAY_MACHINE_GENERATION)]
)
def test_the_generation_requirement_fails_a_command_on_a_machine_of_another_generation(
    tmp_path: Path, content: str, required_generation: int
) -> None:
    generation_file = tmp_path / "generation"
    generation_file.write_text(content)
    leftover = tmp_path / "upload.deb"
    leftover.write_text("uploaded")

    result = _run_generation_requirement(generation_file, required_generation, f"rm -f '{leftover}'")

    assert result.returncode == 1
    assert result.stdout == ""
    assert f"this command is for generation {required_generation}" in result.stderr
    assert not leftover.exists()


# Marking a machine.


def test_the_generation_write_command_marks_a_machine_as_its_postinst_would(tmp_path: Path) -> None:
    generation_file = tmp_path / "etc" / "mngr-machine" / "generation"

    subprocess.run(
        ["sh", "-c", machine_generation_write_command(generation_file, DOORWAY_MACHINE_GENERATION)],
        check=True,
        timeout=30.0,
    )

    assert generation_file.read_text() == "2\n"
    assert stat.S_IMODE(generation_file.stat().st_mode) == 0o644
    assert stat.S_IMODE(generation_file.parent.stat().st_mode) == 0o755
    assert sorted(path.name for path in generation_file.parent.iterdir()) == ["generation"]


def test_the_generation_write_command_replaces_what_the_file_held(tmp_path: Path) -> None:
    generation_file = tmp_path / "generation"
    generation_file.write_text("2\n")

    subprocess.run(
        ["sh", "-c", machine_generation_write_command(generation_file, MACHINE_GENERATION)], check=True, timeout=30.0
    )

    assert generation_file.read_text() == "1\n"


# The vectors the doorway is held to as well (libs/doorway/tests/vectors).

_DOCUMENT_VECTORS_PATH = Path(__file__).resolve().parents[4] / "doorway" / "tests" / "vectors" / "documents.json"


class _DocumentVector(FrozenModel):
    """One case of the vectors: a document as it travels, and the answer a doorway gives it."""

    model_config = ConfigDict(extra="ignore")

    name: str = Field(description="What the case shows.")
    document: str = Field(description="Which of the five documents it is.")
    entries: dict[str, str] = Field(description="The document's entries, as text.")
    document_text: str = Field(description="The document exactly as it travels.")
    files_before: dict[str, str] = Field(description="What the machine holds when the document arrives, path by path.")
    answers: dict[str, str] = Field(description="What the answer says, name by name.")
    explanation: tuple[str, ...] = Field(description="The answer's lines that are neither an answer nor the outcome.")
    outcome: str = Field(description="DONE, FAILED or POLICY_CHANGED.")
    answer_text: str = Field(description="The answer exactly as it travels.")


_DOCUMENT_VECTORS = tuple(
    _DocumentVector.model_validate(case) for case in json.loads(_DOCUMENT_VECTORS_PATH.read_text())["cases"]
)
_FAILED_DOCUMENT_VECTORS = tuple(vector for vector in _DOCUMENT_VECTORS if vector.outcome == "FAILED")
_OUTCOME_MARKER_BY_VECTOR_OUTCOME = {
    "DONE": OUTCOME_DONE_MARKER,
    "FAILED": OUTCOME_FAILED_MARKER,
    "POLICY_CHANGED": OUTCOME_POLICY_CHANGED_MARKER,
}


def test_the_vectors_cover_documents_that_are_done_and_documents_that_fail() -> None:
    assert len(_DOCUMENT_VECTORS) > len(_FAILED_DOCUMENT_VECTORS) > 0


@pytest.mark.parametrize("vector", _DOCUMENT_VECTORS, ids=[vector.name for vector in _DOCUMENT_VECTORS])
def test_a_document_travels_as_the_text_the_doorway_is_tested_with(vector: _DocumentVector) -> None:
    document = {key: value.encode("utf-8") for key, value in vector.entries.items()}

    # An entry the sender has no name for would hold the doorway to a document nothing sends.
    assert set(document) <= _SENT_PART_BY_ENTRY.keys() | _EXPECTED_PART_BY_QUERY_ENTRY.keys()
    assert document_text(document) == vector.document_text
    assert vector.document_text in _remote_command(vector.document, document)


@pytest.mark.parametrize("vector", _DOCUMENT_VECTORS, ids=[vector.name for vector in _DOCUMENT_VECTORS])
def test_an_answer_of_the_doorway_reads_as_what_it_means(vector: _DocumentVector) -> None:
    answers = _parse_answers(vector.answer_text)

    assert {name: value.decode("utf-8") for name, value in answers.items()} == vector.answers
    assert vector.answer_text.splitlines()[-1] == _OUTCOME_MARKER_BY_VECTOR_OUTCOME[vector.outcome]


_READ_STATE_VECTORS = tuple(
    vector for vector in _DOCUMENT_VECTORS if vector.document == "read-state" and vector.outcome == "DONE"
)
_LIST_REQUESTS_VECTORS = tuple(
    vector for vector in _DOCUMENT_VECTORS if vector.document == "list-requests" and vector.outcome == "DONE"
)
_APPLY_STATE_VECTORS = tuple(vector for vector in _DOCUMENT_VECTORS if vector.document == "apply-state")
_APPLIED_STATE_VECTORS = tuple(vector for vector in _APPLY_STATE_VECTORS if vector.outcome == "DONE")
_POLICY_CHANGED_VECTORS = tuple(vector for vector in _APPLY_STATE_VECTORS if vector.outcome == "POLICY_CHANGED")


@pytest.mark.parametrize("vector", _READ_STATE_VECTORS, ids=[vector.name for vector in _READ_STATE_VECTORS])
def test_a_read_of_a_doorway_is_the_state_its_answer_holds(tmp_path: Path, vector: _DocumentVector) -> None:
    request = RemoteStateRequest(is_credential_store_included="include_credential_store" in vector.entries)

    state = read_remote_state(answering_vps(tmp_path, vector.answer_text), request, HostId.generate())

    assert _request_document(request) == {key: value.encode("utf-8") for key, value in vector.entries.items()}
    assert state.package_version == vector.answers["PACKAGE_VERSION"]
    assert str(state.home) == vector.answers["HOME"]
    assert state.encryption_key is not None
    assert state.encryption_key.get_secret_value() == vector.answers["ENCRYPTION_KEY"]
    assert state.listen_password == vector.answers.get("LISTEN_PASSWORD")
    assert state.has_credential_store == (vector.answers["HAS_CREDENTIAL_STORE"] == "1")
    assert state.has_container_tunnel_key == (vector.answers["HAS_CONTAINER_TUNNEL_KEY"] == "1")
    assert state.config_json == vector.answers.get("CONFIG_JSON")
    assert (state.permissions_json is not None) == ("PERMISSIONS_JSON" in vector.answers)
    assert state.permissions_format_version == int(vector.answers.get("PERMISSIONS_FORMAT_VERSION", "0"))
    assert state.policy_fingerprint == vector.answers["POLICY_FINGERPRINT"]
    assert (state.credential_store is not None) == ("CREDENTIALS" in vector.answers)


# The files a machine's fingerprint is made of, and where the vectors keep a file of the latchkey directory.
_POLICY_FILENAMES = (PERMISSIONS_CONFIG_FILENAME, DESKTOP_EGRESS_RULES_FILENAME, PERMISSIONS_FORMAT_VERSION_FILENAME)
_VECTOR_LATCHKEY_PATH_PREFIX = "latchkey/"


def _policy_files_held_before(vector: _DocumentVector) -> dict[str, str]:
    return {
        filename: vector.files_before[f"{_VECTOR_LATCHKEY_PATH_PREFIX}{filename}"]
        for filename in _POLICY_FILENAMES
        if f"{_VECTOR_LATCHKEY_PATH_PREFIX}{filename}" in vector.files_before
    }


def test_the_vectors_cover_a_read_of_a_machine_that_holds_a_policy_and_of_one_that_holds_none() -> None:
    held_counts = {len(_policy_files_held_before(vector)) for vector in _READ_STATE_VECTORS}

    assert {0, len(_POLICY_FILENAMES)} <= held_counts


def test_the_vectors_cover_a_read_that_answers_a_policy_and_one_that_answers_the_stamp_of_a_policy_it_keeps() -> None:
    """A doorway answers the stamp of a policy that is its machine's own, and not the policy."""
    answered = {
        ("PERMISSIONS_JSON" in vector.answers, int(vector.answers["PERMISSIONS_FORMAT_VERSION"]))
        for vector in _READ_STATE_VECTORS
        if PERMISSIONS_CONFIG_FILENAME in _policy_files_held_before(vector)
    }

    assert answered == {(True, 1), (False, 2)}


@pytest.mark.parametrize("vector", _READ_STATE_VECTORS, ids=[vector.name for vector in _READ_STATE_VECTORS])
def test_the_gateways_package_names_a_policy_by_the_fingerprint_the_doorway_names_it_by(
    tmp_path: Path, vector: _DocumentVector
) -> None:
    """A desktop hands a machine the fingerprint it last answered, whichever software the machine ran then."""
    outer = fake_vps(tmp_path)
    latchkey_dir = as_vps(outer).latchkey_dir
    latchkey_dir.mkdir(parents=True, exist_ok=True)
    held = _policy_files_held_before(vector)
    for filename in _POLICY_FILENAMES:
        if filename in held:
            (latchkey_dir / filename).write_text(held[filename])
        else:
            (latchkey_dir / filename).unlink(missing_ok=True)

    state = read_remote_state(outer, RemoteStateRequest(), _HOST_ID)

    assert state.policy_fingerprint == vector.answers["POLICY_FINGERPRINT"]


@pytest.mark.parametrize("vector", _APPLIED_STATE_VECTORS, ids=[vector.name for vector in _APPLIED_STATE_VECTORS])
def test_an_update_a_doorway_applied_answers_the_fingerprint_of_the_policy_it_then_holds(
    tmp_path: Path, vector: _DocumentVector
) -> None:
    fingerprint = apply_remote_state(
        answering_vps(tmp_path, vector.answer_text), RemoteStateUpdate(permissions_json='{"rules": []}'), _HOST_ID
    )

    assert fingerprint == vector.answers["POLICY_FINGERPRINT"]


def test_the_vectors_cover_an_update_made_from_another_policy_than_the_machine_holds() -> None:
    assert len(_POLICY_CHANGED_VECTORS) > 0


@pytest.mark.parametrize("vector", _POLICY_CHANGED_VECTORS, ids=[vector.name for vector in _POLICY_CHANGED_VECTORS])
def test_an_update_a_doorway_refused_for_its_policy_raises_policy_changed(
    tmp_path: Path, vector: _DocumentVector
) -> None:
    update = RemoteStateUpdate(
        permissions_json=vector.entries["permissions_json"],
        expected_policy_fingerprint=MachinePolicyFingerprint(vector.entries["expected_policy_fingerprint"]),
    )

    with pytest.raises(MachinePolicyChangedError):
        apply_remote_state(answering_vps(tmp_path, vector.answer_text), update, _HOST_ID)


@pytest.mark.parametrize("vector", _LIST_REQUESTS_VECTORS, ids=[vector.name for vector in _LIST_REQUESTS_VECTORS])
def test_the_requests_a_doorway_lists_read_as_the_requests_a_machine_filed(
    tmp_path: Path, vector: _DocumentVector
) -> None:
    listed = json.loads(vector.answers["FILED_PERMISSION_REQUESTS"])

    requests = read_filed_permission_requests(answering_vps(tmp_path, vector.answer_text), HostId.generate())

    assert [(request.request_id, request.body) for request in requests] == [
        (record["request_id"], record["body"]) for record in listed
    ]


@pytest.mark.parametrize("vector", _FAILED_DOCUMENT_VECTORS, ids=[vector.name for vector in _FAILED_DOCUMENT_VECTORS])
def test_a_failed_answer_of_the_doorway_raises_with_its_reason(tmp_path: Path, vector: _DocumentVector) -> None:
    outer = answering_vps(tmp_path, vector.answer_text)

    with pytest.raises(MachineTransferError) as raised:
        read_remote_state(outer, RemoteStateRequest(), HostId.generate())

    assert vector.explanation[0].removeprefix("Error: ")[:60] in str(raised.value)
