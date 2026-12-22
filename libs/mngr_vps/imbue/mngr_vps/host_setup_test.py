import base64
import os
import subprocess
from pathlib import Path
from typing import Any
from typing import cast

import pytest
from pydantic import ConfigDict
from pydantic import Field

from imbue.imbue_common.container_meminfo_publisher import CONTAINER_HOST_MEMINFO_FILE_NAME
from imbue.imbue_common.mutable_model import MutableModel
from imbue.mngr.interfaces.data_types import CommandResult
from imbue.mngr.interfaces.host import OuterHostInterface
from imbue.mngr.providers.ssh_host_setup import JOURNALD_DROP_IN_PATH
from imbue.mngr_vps.container_setup import LABEL_HOST_ID
from imbue.mngr_vps.errors import VpsProvisioningError
from imbue.mngr_vps.host_setup import CONTAINER_MEMINFO_UNIT_NAME
from imbue.mngr_vps.host_setup import CONTAINER_MEMORY_RESERVE_MIB
from imbue.mngr_vps.host_setup import CONTAINER_MEMORY_UNIT_NAME
from imbue.mngr_vps.host_setup import ContainerMemoryCapProbe
from imbue.mngr_vps.host_setup import ContainerMemoryReservePolicy
from imbue.mngr_vps.host_setup import FIXED_RESERVE_VM_MEMORY_GUARD
from imbue.mngr_vps.host_setup import MNGR_SSHD_DROP_IN_PATH
from imbue.mngr_vps.host_setup import PINNED_DOCKER_VERSION
from imbue.mngr_vps.host_setup import PINNED_GVISOR_RELEASE
from imbue.mngr_vps.host_setup import SCALED_RESERVE_VM_MEMORY_GUARD
from imbue.mngr_vps.host_setup import _render_container_cap_mib_arithmetic
from imbue.mngr_vps.host_setup import apply_host_setup_on_outer
from imbue.mngr_vps.host_setup import build_apply_container_memory_cap_command
from imbue.mngr_vps.host_setup import build_host_setup_steps
from imbue.mngr_vps.host_setup import build_remote_script_command
from imbue.mngr_vps.host_setup import container_memory_reserve_mib
from imbue.mngr_vps.host_setup import expected_container_memory_cap_bytes
from imbue.mngr_vps.host_setup import parse_container_memory_cap_probe
from imbue.mngr_vps.host_setup import parse_mem_total_kib
from imbue.mngr_vps.host_setup import render_container_meminfo_publisher_script
from imbue.mngr_vps.host_setup import render_container_memory_reconcile_script
from imbue.mngr_vps.host_setup import render_gvisor_binary_install_script
from imbue.mngr_vps.host_setup import render_sshd_drop_in_stage_script
from imbue.mngr_vps.host_setup import render_vm_tmp_mount_unit
from imbue.mngr_vps.testing import corrupt_fake_gvisor_release
from imbue.mngr_vps.testing import make_fake_gvisor_release
from imbue.mngr_vps.testing import read_runsc_version
from imbue.mngr_vps.testing import write_fake_runsc
from imbue.mngr_vps.testing import write_gvisor_install_tool_shims


class _StubOuter(MutableModel):
    """Records each idempotent command and returns canned results from a FIFO."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    responses: list[CommandResult] = Field(default_factory=list, description="FIFO of responses; default-success")
    recorded_commands: list[str] = Field(default_factory=list, description="Each command recorded in order")

    def get_name(self) -> str:
        return "stub-outer"

    def execute_idempotent_command(
        self,
        command: str,
        user: str | None = None,
        cwd: Any = None,
        env: Any = None,
        timeout_seconds: float | None = None,
    ) -> CommandResult:
        self.recorded_commands.append(command)
        if self.responses:
            return self.responses.pop(0)
        return CommandResult(stdout="", stderr="", success=True)


def _outer(*responses: CommandResult) -> OuterHostInterface:
    return cast(OuterHostInterface, _StubOuter(responses=list(responses)))


def _stub(outer: OuterHostInterface) -> _StubOuter:
    return cast(_StubOuter, outer)


def _decode_remote_command(command: str) -> str:
    """Recover the original script from an ``echo <b64> | base64 -d | sh`` command."""
    encoded = command.split(" | ", 1)[0].removeprefix("echo ")
    return base64.b64decode(encoded).decode("utf-8")


def test_build_host_setup_steps_minimal_order() -> None:
    steps = build_host_setup_steps(install_gvisor_runtime=False, is_qemu_purge_enabled=False)
    descriptions = [step.description for step in steps]
    # The bounds step needs jq from the base packages and must precede the Docker
    # install so the daemon starts with the bounds.
    assert descriptions[0].startswith("Keep the VM's /tmp on its disk")
    assert descriptions[1].startswith("Install base packages")
    assert descriptions[2].startswith("Bound container logs")
    assert "Docker" in descriptions[3]
    assert descriptions[4].startswith("Install the sshd drop-in")
    assert descriptions[5].startswith("Install the every-boot container memory cap")
    assert descriptions[6].startswith("Install the container memory headroom publisher")
    assert len(descriptions) == 7
    assert not any("gVisor" in d or "runsc" in d for d in descriptions)
    assert not any("qemu" in d for d in descriptions)


def test_vm_tmp_mount_step_overrides_the_distro_tmpfs_and_restarts_only_when_tmp_is_not_the_bind() -> None:
    steps = build_host_setup_steps(install_gvisor_runtime=False, is_qemu_purge_enabled=False)
    tmp_step = next(step for step in steps if step.description.startswith("Keep the VM's /tmp"))
    unit = render_vm_tmp_mount_unit()
    assert unit in tmp_step.script
    assert "What=/var/lib/mngr-tmp\nWhere=/tmp\nType=none\nOptions=bind,nosuid,nodev" in unit
    assert "WantedBy=local-fs.target" in unit
    assert "install -d -m 1777 /var/lib/mngr-tmp" in tmp_step.script
    # The unit is content-converged, and the bind is only (re)started when /tmp is
    # currently something else: the distro tmpfs on a first boot, nothing on a
    # Debian 12 image, and never again once the bind is in place.
    assert "cmp -s" in tmp_step.script
    assert tmp_step.script.index("cmp -s") < tmp_step.script.index("systemctl enable tmp.mount")
    assert "if ! findmnt -no SOURCE /tmp 2>/dev/null | grep -q '/var/lib/mngr-tmp\\]$'; then" in tmp_step.script
    assert "systemctl restart tmp.mount" in tmp_step.script
    assert tmp_step.script.rstrip().endswith("findmnt -no SOURCE /tmp | grep -q '/var/lib/mngr-tmp\\]$'")


def test_build_host_setup_steps_pins_docker_version() -> None:
    steps = build_host_setup_steps(install_gvisor_runtime=False, is_qemu_purge_enabled=False)
    docker_step = next(step for step in steps if "Docker" in step.description)
    # The apt version is derived per-distro from /etc/os-release at run time (so
    # the same step works on Debian-family Vultr/OVH/AWS outers and on GCP's
    # Ubuntu), so assert the pinned core + the derivation rather than a literal.
    assert PINNED_DOCKER_VERSION in docker_step.script
    assert 'DOCKER_APT_VERSION="' in docker_step.script
    assert "~${ID}.${VERSION_ID}~${VERSION_CODENAME}" in docker_step.script
    assert 'docker-ce="${DOCKER_APT_VERSION}"' in docker_step.script
    assert "--allow-downgrades" in docker_step.script
    assert "get.docker.com" not in docker_step.script


def test_sshd_drop_in_step_installs_the_full_hardening_set_and_restarts_only_on_change() -> None:
    steps = build_host_setup_steps(install_gvisor_runtime=False, is_qemu_purge_enabled=False)
    sshd_step = next(step for step in steps if step.description.startswith("Install the sshd drop-in"))
    assert MNGR_SSHD_DROP_IN_PATH == "/etc/ssh/sshd_config.d/60-mngr.conf"
    assert ">> /etc/ssh/sshd_config" not in sshd_step.script
    for line in (
        "MaxSessions 100",
        "MaxStartups 100:30:200",
        "PermitRootLogin prohibit-password",
        "PasswordAuthentication no",
        "KbdInteractiveAuthentication no",
    ):
        assert line in sshd_step.script
    # OpenSSH >= 9.8 (Debian 13) penalizes unauthenticated connections per source
    # address, which locks out mngr's own probes; the keyword aborts older sshds,
    # so it is written only when the running sshd advertises it.
    assert "sshd -T 2>/dev/null | grep -qi '^persourcepenalties'" in sshd_step.script
    assert "printf 'PerSourcePenalties no\\n' >>" in sshd_step.script
    # The staged file is compared against the installed one, so a re-run (every GCE
    # boot, an OVH re-provision) restarts sshd only when the content changed.
    assert f'cmp -s "$MNGR_SSHD_STAGE/60-mngr.conf" {MNGR_SSHD_DROP_IN_PATH}' in sshd_step.script
    assert sshd_step.script.count("systemctl restart ssh 2>/dev/null") == 1
    assert sshd_step.script.index("cmp -s") < sshd_step.script.index("systemctl restart ssh")


def test_sshd_drop_in_stage_script_writes_to_the_given_path() -> None:
    # The GCE startup script stages the same content into its own temp dir, so
    # the renderer takes the destination and the two writers cannot drift.
    staged = render_sshd_drop_in_stage_script("$STAGE/60-mngr.conf")
    assert staged.count('"$STAGE/60-mngr.conf"') == 2
    assert staged.startswith("printf 'MaxSessions 100\\nMaxStartups 100:30:200\\n")


def test_docker_daemon_bounds_step_merges_daemon_json_and_restarts_only_on_change() -> None:
    steps = build_host_setup_steps(install_gvisor_runtime=False, is_qemu_purge_enabled=False)
    bounds_step = next(step for step in steps if step.description.startswith("Bound container logs"))
    # Merged with jq (``runsc install`` also writes daemon.json), both sides
    # canonicalized so formatting differences never trigger a docker restart.
    assert "jq -S . /etc/docker/daemon.json" in bounds_step.script
    assert "'. * $bounds'" in bounds_step.script
    assert '"log-driver": "json-file"' in bounds_step.script
    assert '"max-size": "50m"' in bounds_step.script
    assert '"max-file": "3"' in bounds_step.script
    assert '"defaultKeepStorage": "1GB"' in bounds_step.script
    # Docker is restarted only when the merged file differs AND the daemon is
    # already running (on first boot it is installed afterwards).
    assert "if systemctl is-active --quiet docker; then systemctl restart docker; fi" in bounds_step.script
    assert bounds_step.script.index("cmp -s") < bounds_step.script.index("systemctl restart docker")
    assert JOURNALD_DROP_IN_PATH in bounds_step.script
    assert "SystemMaxUse=512M" in bounds_step.script
    assert bounds_step.script.count("systemctl restart systemd-journald") == 1


def test_container_memory_reconciler_step_installs_an_enabled_unit_guarded_on_change() -> None:
    steps = build_host_setup_steps(install_gvisor_runtime=False, is_qemu_purge_enabled=False)
    memory_step = next(step for step in steps if "container memory cap" in step.description)
    assert render_container_memory_reconcile_script(ContainerMemoryReservePolicy.FIXED) in memory_step.script
    assert "ExecStart=/usr/local/sbin/mngr-vps-container-memory.sh" in memory_step.script
    assert "After=docker.service" in memory_step.script
    assert f"systemctl enable {CONTAINER_MEMORY_UNIT_NAME}" in memory_step.script
    assert memory_step.script.index("cmp -s") < memory_step.script.index("systemctl daemon-reload")


def test_container_memory_reconcile_script_caps_labelled_containers_at_mem_total_minus_the_reserve() -> None:
    script = render_container_memory_reconcile_script(ContainerMemoryReservePolicy.FIXED)
    assert script.startswith("#!/bin/sh\n")
    assert "awk '/^MemTotal:/{print $2}' /proc/meminfo" in script
    assert f"cap_mib=$(( total_kib / 1024 - {CONTAINER_MEMORY_RESERVE_MIB} ))" in script
    # Only VM-sized mngr agent containers are touched (an explicit --memory keeps
    # its cap), and swap is pinned to the cap so the container is shed under
    # pressure instead of thrashing.
    assert f'docker ps -aq --filter "label={LABEL_HOST_ID}" --filter "label=com.imbue.mngr.memory-cap=vm"' in script
    assert 'docker update --memory "${cap_mib}m" --memory-swap "${cap_mib}m"' in script
    assert 'if [ "$cap_mib" -le 0 ]; then exit 0; fi' in script


def test_container_meminfo_publisher_step_installs_a_restarting_unit_guarded_on_change() -> None:
    steps = build_host_setup_steps(install_gvisor_runtime=False, is_qemu_purge_enabled=False)
    publisher_step = next(step for step in steps if "memory headroom publisher" in step.description)
    assert render_container_meminfo_publisher_script() in publisher_step.script
    assert "ExecStart=/usr/local/sbin/mngr-vps-container-meminfo.pl" in publisher_step.script
    assert "Restart=always" in publisher_step.script
    assert "After=docker.service" in publisher_step.script
    assert f"systemctl enable {CONTAINER_MEMINFO_UNIT_NAME}" in publisher_step.script
    assert f"systemctl restart {CONTAINER_MEMINFO_UNIT_NAME}" in publisher_step.script
    assert publisher_step.script.index("cmp -s") < publisher_step.script.index("systemctl daemon-reload")


def test_container_meminfo_publisher_script_reads_each_labelled_containers_cgroup_into_its_volume() -> None:
    script = render_container_meminfo_publisher_script()
    assert script.startswith("#!/usr/bin/perl\n")
    assert subprocess.run(["perl", "-c"], input=script.encode(), capture_output=True).returncode == 0
    # The containers are found by mngr's label, their volume by the in-container mount path, and the
    # headroom is read from the container's own cgroup under docker's systemd slice.
    assert f"my $host_id_label = '{LABEL_HOST_ID}';" in script
    assert "my $volume_mount_path = '/mngr-vol';" in script
    # The volume is written at its bind source, the subvolume itself, not docker's own mount of it.
    assert "docker_output('volume', 'inspect', '--format', '{{.Options.device}}', $volume_name)" in script
    assert f"my $file_name = '{CONTAINER_HOST_MEMINFO_FILE_NAME}';" in script
    assert "my $cgroup_parent = '/sys/fs/cgroup/system.slice';" in script
    assert "docker-$container_id.scope" in script
    assert 'read_first_line("$cgroup_dir/memory.max")' in script
    # The format earlyoom's --host-meminfo reads; an uncapped container gets no file.
    assert '"MemTotal: %15d kB\\nMemAvailable: %15d kB\\nTimestamp: %15d\\n"' in script
    assert "if ($limit eq 'max') {" in script


def test_apply_container_memory_cap_command_starts_the_unit_only_when_installed() -> None:
    command = build_apply_container_memory_cap_command("mngr-my-host")
    assert f"if [ -f /etc/systemd/system/{CONTAINER_MEMORY_UNIT_NAME} ]; then systemctl start" in command
    assert "echo mngr-memory-unit=absent" in command
    assert command.endswith("docker inspect --format '{{.HostConfig.Memory}}' mngr-my-host")


def test_parse_mem_total_kib_reads_one_integer_line() -> None:
    assert parse_mem_total_kib("8136000\n") == 8136000
    for bad_stdout in ("", "8136000\n1\n", "MemTotal: 8136000 kB\n"):
        with pytest.raises(VpsProvisioningError, match="MemTotal probe output"):
            parse_mem_total_kib(bad_stdout)


def test_parse_container_memory_cap_probe_returns_the_probe_when_the_unit_is_present() -> None:
    assert parse_container_memory_cap_probe("mngr-memory-unit=present\n8136000\n7516192768\n") == (
        ContainerMemoryCapProbe(mem_total_kib=8136000, container_memory_bytes=7516192768)
    )


def test_parse_container_memory_cap_probe_returns_none_when_the_unit_is_absent() -> None:
    assert parse_container_memory_cap_probe("mngr-memory-unit=absent\n8136000\n0\n") is None


@pytest.mark.parametrize("stdout", ["", "garbage\n1\n2\n", "mngr-memory-unit=present\nnot-a-number\n0\n"])
def test_parse_container_memory_cap_probe_rejects_unexpected_output(stdout: str) -> None:
    with pytest.raises(VpsProvisioningError, match="probe output"):
        parse_container_memory_cap_probe(stdout)


def test_expected_container_memory_cap_bytes_under_the_fixed_reserve() -> None:
    # An 8 GB GCE / Azure VM (MemTotal 8136000 KiB) is capped at 7945 - 1024 = 6921 MiB.
    fixed = ContainerMemoryReservePolicy.FIXED
    assert expected_container_memory_cap_bytes(8136000, fixed) == 6921 * 1024 * 1024
    assert expected_container_memory_cap_bytes(CONTAINER_MEMORY_RESERVE_MIB * 1024, fixed) is None
    assert expected_container_memory_cap_bytes(512 * 1024, fixed) is None
    # The fixed reserve does not grow with the VM: a 32 GiB VM (31748 MiB) keeps back the same 1 GiB.
    assert expected_container_memory_cap_bytes(32510820, fixed) == 30724 * 1024 * 1024


def test_scaled_reserve_holds_back_a_sixteenth_of_ram_and_never_less_than_the_fixed_reserve() -> None:
    scaled = ContainerMemoryReservePolicy.SCALED
    # A 32 GiB EC2 instance reports 31748 MiB: 1984 MiB held back, the container capped at 29764 MiB.
    assert container_memory_reserve_mib(32510820, scaled) == 1984
    assert expected_container_memory_cap_bytes(32510820, scaled) == 29764 * 1024 * 1024
    # At 16 GiB and under, a sixteenth is less than the fixed reserve, so nothing changes.
    assert container_memory_reserve_mib(16 * 1024 * 1024, scaled) == CONTAINER_MEMORY_RESERVE_MIB
    assert expected_container_memory_cap_bytes(8136000, scaled) == expected_container_memory_cap_bytes(
        8136000, ContainerMemoryReservePolicy.FIXED
    )
    assert expected_container_memory_cap_bytes(512 * 1024, scaled) is None


@pytest.mark.parametrize("reserve_policy", list(ContainerMemoryReservePolicy))
@pytest.mark.parametrize(
    "mem_total_kib", [512 * 1024, 1024 * 1024, 4039952, 8136000, 16384 * 1024, 17 * 1024 * 1024, 32510820, 65873456]
)
def test_expected_container_memory_cap_bytes_matches_the_reconcile_script_arithmetic(
    reserve_policy: ContainerMemoryReservePolicy, mem_total_kib: int
) -> None:
    """The create fails on a cap that is not the expected one, so the shell and Python sums must never drift."""
    shell = f"total_kib={mem_total_kib}\n{_render_container_cap_mib_arithmetic(reserve_policy)}\necho $cap_mib"
    cap_mib = int(subprocess.run(["sh", "-c", shell], capture_output=True, text=True, check=True).stdout)

    expected_bytes = expected_container_memory_cap_bytes(mem_total_kib, reserve_policy)

    assert (cap_mib * 1024 * 1024 if cap_mib > 0 else None) == expected_bytes


def test_container_memory_reconcile_script_scales_the_reserve_under_the_scaled_policy() -> None:
    script = render_container_memory_reconcile_script(ContainerMemoryReservePolicy.SCALED)
    assert "reserve_mib=$(( total_mib / 16 ))" in script
    assert f'if [ "$reserve_mib" -lt {CONTAINER_MEMORY_RESERVE_MIB} ]' in script
    assert "cap_mib=$(( total_mib - reserve_mib ))" in script
    # Everything around the sum is the fixed script's.
    assert 'docker update --memory "${cap_mib}m" --memory-swap "${cap_mib}m"' in script
    assert 'if [ "$cap_mib" -le 0 ]; then exit 0; fi' in script


def test_build_host_setup_steps_keeps_the_fixed_reserve_and_the_task_dump_unless_told_otherwise() -> None:
    """A caller that names no guard (an imbue_cloud pool host, OVH, Vultr) must get exactly what it always got."""
    default_steps = build_host_setup_steps(install_gvisor_runtime=True, is_qemu_purge_enabled=True)
    assert default_steps == build_host_setup_steps(
        install_gvisor_runtime=True, is_qemu_purge_enabled=True, memory_guard=FIXED_RESERVE_VM_MEMORY_GUARD
    )
    assert not any("oom_dump_tasks" in step.script for step in default_steps)
    memory_step = next(step for step in default_steps if "container memory cap" in step.description)
    assert render_container_memory_reconcile_script(ContainerMemoryReservePolicy.FIXED) in memory_step.script


def test_build_host_setup_steps_with_the_scaled_guard_scales_the_reserve_and_turns_the_task_dump_off() -> None:
    steps = build_host_setup_steps(
        install_gvisor_runtime=False, is_qemu_purge_enabled=False, memory_guard=SCALED_RESERVE_VM_MEMORY_GUARD
    )
    memory_step = next(step for step in steps if "container memory cap" in step.description)
    assert render_container_memory_reconcile_script(ContainerMemoryReservePolicy.SCALED) in memory_step.script
    (oom_step,) = [step for step in steps if "out-of-memory kill" in step.description]
    # Written as a drop-in so it holds across reboots, and loaded at once so it holds before the next one.
    assert "printf 'vm.oom_dump_tasks = 0\\n' > /etc/sysctl.d/90-mngr-oom.conf" in oom_step.script
    assert "sysctl -q -p /etc/sysctl.d/90-mngr-oom.conf" in oom_step.script
    assert len(steps) == len(build_host_setup_steps(install_gvisor_runtime=False, is_qemu_purge_enabled=False)) + 1


def test_build_host_setup_steps_includes_gvisor_when_requested() -> None:
    steps = build_host_setup_steps(install_gvisor_runtime=True, is_qemu_purge_enabled=False)
    gvisor_step = next(step for step in steps if "gVisor" in step.description)
    assert f"gvisor/releases/release/{PINNED_GVISOR_RELEASE}" in gvisor_step.script
    # runsc is registered with --overlay2=none so the container's writable layer
    # persists across a docker restart (the default per-sandbox overlay loses it).
    assert "runsc install -- --overlay2=none" in gvisor_step.script
    # The daemon (re)registration is skipped when the flag is already configured.
    assert "--overlay2=none' /etc/docker/daemon.json" in gvisor_step.script


def test_build_host_setup_steps_includes_qemu_purge_when_requested() -> None:
    steps = build_host_setup_steps(install_gvisor_runtime=False, is_qemu_purge_enabled=True)
    qemu_step = next(step for step in steps if "qemu" in step.description)
    assert "apt-get purge --auto-remove -y 'qemu*'" in qemu_step.script
    assert "dpkg -l | grep -q qemu" in qemu_step.script


def test_build_host_setup_steps_excludes_ssh_host_key_injection() -> None:
    # SSH host-key injection is first-boot-only and must NOT be re-runnable, or a
    # re-provision would reset the VPS root host key and break known_hosts.
    steps = build_host_setup_steps(install_gvisor_runtime=True, is_qemu_purge_enabled=True)
    for step in steps:
        assert "ssh_deletekeys" not in step.script
        assert "ed25519_private" not in step.script
        assert "ssh_keys" not in step.script


def test_remote_script_command_round_trips() -> None:
    script = "set -e\necho 'hello $(world)'\nprintf '\\n'"
    command = build_remote_script_command(script)
    assert command.endswith("| base64 -d | sh")
    assert _decode_remote_command(command) == script


def test_apply_host_setup_on_outer_runs_all_steps() -> None:
    outer = _outer()
    apply_host_setup_on_outer(outer, install_gvisor_runtime=True, is_qemu_purge_enabled=True)
    expected_steps = build_host_setup_steps(install_gvisor_runtime=True, is_qemu_purge_enabled=True)
    recorded = _stub(outer).recorded_commands
    assert len(recorded) == len(expected_steps)
    # Each recorded command must decode back to the corresponding step's script.
    for command, step in zip(recorded, expected_steps, strict=True):
        assert _decode_remote_command(command) == step.script


def test_apply_host_setup_on_outer_omits_optional_steps_when_disabled() -> None:
    with_optional = _outer()
    apply_host_setup_on_outer(with_optional, install_gvisor_runtime=True, is_qemu_purge_enabled=True)
    without_optional = _outer()
    apply_host_setup_on_outer(without_optional, install_gvisor_runtime=False, is_qemu_purge_enabled=False)
    # Enabling gVisor + qemu purge adds exactly two more commands.
    assert len(_stub(with_optional).recorded_commands) == len(_stub(without_optional).recorded_commands) + 2


def test_apply_host_setup_on_outer_applies_the_memory_guard_it_is_given() -> None:
    outer = _outer()
    apply_host_setup_on_outer(
        outer, install_gvisor_runtime=False, is_qemu_purge_enabled=False, memory_guard=SCALED_RESERVE_VM_MEMORY_GUARD
    )
    expected_steps = build_host_setup_steps(
        install_gvisor_runtime=False, is_qemu_purge_enabled=False, memory_guard=SCALED_RESERVE_VM_MEMORY_GUARD
    )
    assert [_decode_remote_command(command) for command in _stub(outer).recorded_commands] == [
        step.script for step in expected_steps
    ]


def test_apply_host_setup_on_outer_raises_on_step_failure() -> None:
    outer = _outer(
        CommandResult(stdout="", stderr="", success=True),
        CommandResult(stdout="", stderr="", success=True),
        CommandResult(stdout="", stderr="", success=True),
        CommandResult(stdout="", stderr="E: version not found", success=False),
    )
    with pytest.raises(VpsProvisioningError, match="Docker"):
        apply_host_setup_on_outer(outer, install_gvisor_runtime=False, is_qemu_purge_enabled=False)
    assert len(_stub(outer).recorded_commands) == 4


def _run_gvisor_install(release_url: str, install_dir: Path, shim_dir: Path) -> subprocess.CompletedProcess[str]:
    script = render_gvisor_binary_install_script(release_url, "20261102", str(install_dir))
    return subprocess.run(
        ["sh", "-c", script],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{shim_dir}{os.pathsep}{os.environ['PATH']}"},
        timeout=60,
    )


def _install_root(tmp_path: Path) -> tuple[Path, Path]:
    install_dir = tmp_path / "usr" / "local" / "bin"
    install_dir.mkdir(parents=True)
    shim_dir = tmp_path / "shims"
    write_gvisor_install_tool_shims(shim_dir)
    return install_dir, shim_dir


def test_gvisor_install_puts_runsc_its_shim_and_sidecars_side_by_side(tmp_path: Path) -> None:
    install_dir, shim_dir = _install_root(tmp_path)
    release_url = make_fake_gvisor_release(tmp_path / "release", "20261102")

    result = _run_gvisor_install(release_url, install_dir, shim_dir)

    assert result.returncode == 0, result.stderr
    assert read_runsc_version(install_dir) == "runsc version release-20261102.0"
    assert (install_dir / "containerd-shim-runsc-v1").exists()
    # runsc finds its sidecars next to its own binary.
    assert (install_dir / "gvisor-bin" / "gvisor_sentry").exists()
    assert not list((tmp_path / "usr" / "local").glob(".mngr-gvisor.*"))


def test_gvisor_install_upgrades_an_older_runsc_in_place(tmp_path: Path) -> None:
    install_dir, shim_dir = _install_root(tmp_path)
    write_fake_runsc(install_dir / "runsc", "20260601")
    (install_dir / "containerd-shim-runsc-v1").write_text("old shim\n")
    release_url = make_fake_gvisor_release(tmp_path / "release", "20261102")

    result = _run_gvisor_install(release_url, install_dir, shim_dir)

    assert result.returncode == 0, result.stderr
    assert read_runsc_version(install_dir) == "runsc version release-20261102.0"
    assert (install_dir / "containerd-shim-runsc-v1").read_text() != "old shim\n"
    assert (install_dir / "gvisor-bin" / "gvisor_sentry").exists()


def test_gvisor_install_downloads_nothing_when_the_pinned_release_is_installed(tmp_path: Path) -> None:
    install_dir, shim_dir = _install_root(tmp_path)
    write_fake_runsc(install_dir / "runsc", "20261102")

    # No release exists at the URL, so any download would fail the script.
    result = _run_gvisor_install((tmp_path / "no-such-release").as_uri(), install_dir, shim_dir)

    assert result.returncode == 0, result.stderr
    assert sorted(path.name for path in install_dir.iterdir()) == ["runsc"]


def test_gvisor_install_leaves_the_installed_runsc_alone_when_the_tarball_fails_its_checksum(tmp_path: Path) -> None:
    install_dir, shim_dir = _install_root(tmp_path)
    write_fake_runsc(install_dir / "runsc", "20260601")
    release_url = make_fake_gvisor_release(tmp_path / "release", "20261102")
    corrupt_fake_gvisor_release(tmp_path / "release")

    result = _run_gvisor_install(release_url, install_dir, shim_dir)

    assert result.returncode != 0
    assert read_runsc_version(install_dir) == "runsc version release-20260601.0"
    assert not list((tmp_path / "usr" / "local").glob(".mngr-gvisor.*"))
    assert not (install_dir / "gvisor-bin").exists()
