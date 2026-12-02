import subprocess
from pathlib import Path

import pytest

from imbue.mngr.interfaces.data_types import CommandResult
from imbue.mngr_latchkey.docker_bridge import DockerBridge
from imbue.mngr_latchkey.docker_bridge import DockerBridgeAddressError
from imbue.mngr_latchkey.docker_bridge import _RESOLVE_BRIDGE_SCRIPT
from imbue.mngr_latchkey.docker_bridge import resolve_docker_bridge
from imbue.mngr_latchkey.primitives import DebianArchitecture
from imbue.mngr_latchkey.remote._machine import MACHINE_GENERATION_FILE
from imbue.mngr_latchkey.remote._machine import OUTCOME_MACHINE_NEWER_MARKER
from imbue.mngr_latchkey.remote._machine import machine_generation_check
from imbue.mngr_latchkey.remote.errors import MachineNewerError
from imbue.mngr_latchkey.remote.mock_outer_host_test import scripted_outer


def test_resolve_docker_bridge_returns_the_probed_address_and_the_machines_generation() -> None:
    outer, stub = scripted_outer(docker_bridge_address="172.18.0.1", machine_generation=2)
    assert resolve_docker_bridge(outer) == DockerBridge(
        address="172.18.0.1", machine_generation=2, debian_architecture=DebianArchitecture("amd64")
    )
    assert "addr show docker0" in stub.recorded[-1].command


def test_resolve_docker_bridge_asks_dpkg_for_the_architecture_in_the_same_command() -> None:
    outer, stub = scripted_outer(debian_architecture="arm64")

    assert resolve_docker_bridge(outer).debian_architecture == "arm64"
    (command,) = stub.recorded_commands()
    assert "dpkg --print-architecture" in command
    assert "addr show docker0" in command


def test_resolve_docker_bridge_answers_no_architecture_for_a_machine_that_names_none() -> None:
    """A machine with no dpkg is still a machine of generation 1 a pass can install the gateway on."""
    outer, _ = scripted_outer(docker_bridge_address="172.18.0.1", debian_architecture="")

    assert resolve_docker_bridge(outer) == DockerBridge(
        address="172.18.0.1", machine_generation=1, debian_architecture=None
    )


def test_the_probe_names_the_architecture_dpkg_names_and_nothing_where_there_is_no_dpkg(tmp_path: Path) -> None:
    """The probe's own line, run under a real shell with a stand-in ``dpkg`` first on its path and then with none."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    dpkg = fake_bin / "dpkg"
    dpkg.write_text("#!/bin/sh\n[ \"$1\" = --print-architecture ] && printf 'arm64\\n'\n")
    dpkg.chmod(0o755)
    architecture_line = next(line for line in _RESOLVE_BRIDGE_SCRIPT.splitlines() if "dpkg" in line)

    with_dpkg = subprocess.run(
        ["/bin/sh", "-c", architecture_line], env={"PATH": str(fake_bin)}, capture_output=True, text=True, check=True
    )
    without_dpkg = subprocess.run(
        ["/bin/sh", "-c", architecture_line],
        env={"PATH": str(tmp_path / "empty")},
        capture_output=True,
        text=True,
        check=True,
    )

    assert with_dpkg.stdout == "MNGR_LATCHKEY_ARCHITECTURE=arm64\n"
    assert without_dpkg.stdout == "MNGR_LATCHKEY_ARCHITECTURE=\n"


@pytest.mark.parametrize("generation_lines", ["", "MNGR_LATCHKEY_GENERATION=two\n", "MNGR_LATCHKEY_GENERATION=\n"])
def test_resolve_docker_bridge_raises_when_the_probe_does_not_say_the_generation(generation_lines: str) -> None:
    outer, _ = scripted_outer(
        result_by_substring={
            "addr show docker0": CommandResult(stdout=f"{generation_lines}172.18.0.1\n", stderr="", success=True)
        }
    )
    with pytest.raises(DockerBridgeAddressError, match="Could not read the generation"):
        resolve_docker_bridge(outer)


def test_resolve_docker_bridge_raises_when_the_probe_fails() -> None:
    outer, _ = scripted_outer(
        result_by_substring={
            "addr show docker0": CommandResult(stdout="", stderr="ip: command not found", success=False)
        }
    )
    with pytest.raises(DockerBridgeAddressError, match="ip: command not found"):
        resolve_docker_bridge(outer)


@pytest.mark.parametrize("answer", ["", "0.0.0.0", "::", "[::]", "*"])
def test_resolve_docker_bridge_refuses_a_wildcard_answer(answer: str) -> None:
    # Failing closed: a wildcard is what a caller would end up binding if it
    # took the answer at face value, and on a VPS that is the public interface.
    outer, _ = scripted_outer(docker_bridge_address=answer)
    with pytest.raises(DockerBridgeAddressError, match="Could not resolve a docker bridge address"):
        resolve_docker_bridge(outer)


def test_resolve_docker_bridge_stops_at_a_machine_of_a_newer_generation() -> None:
    """The probe is a pass's first command, so it carries the check that finds a newer machine before any upload."""
    outer, stub = scripted_outer(
        result_by_substring={
            "addr show docker0": CommandResult(stdout=f"{OUTCOME_MACHINE_NEWER_MARKER}\n", stderr="", success=True)
        }
    )

    with pytest.raises(MachineNewerError):
        resolve_docker_bridge(outer)

    command = stub.recorded[-1].command
    check = machine_generation_check(MACHINE_GENERATION_FILE, None)
    assert command.startswith(check + "\n")
    assert command.index(check) < command.index("addr show docker0")
