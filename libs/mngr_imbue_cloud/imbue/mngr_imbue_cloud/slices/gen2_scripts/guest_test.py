import os
import subprocess
import time
from collections.abc import Generator
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import yaml
from inline_snapshot import snapshot

from imbue.imbue_common.container_meminfo_publisher import CONTAINER_MEMORY_HEADROOM_RESERVE_BYTES
from imbue.mngr.utils.polling import poll_for_value
from imbue.mngr.utils.polling import poll_until
from imbue.mngr_imbue_cloud.slices.gen2_scripts.guest import GEN2_CIDATA_FILE_NAMES
from imbue.mngr_imbue_cloud.slices.gen2_scripts.guest import Gen2SliceCidata
from imbue.mngr_imbue_cloud.slices.gen2_scripts.guest import build_qemu_slice_meta_data
from imbue.mngr_imbue_cloud.slices.gen2_scripts.guest import build_qemu_slice_network_config
from imbue.mngr_imbue_cloud.slices.gen2_scripts.guest import build_qemu_slice_user_data
from imbue.mngr_imbue_cloud.slices.gen2_scripts.guest import render_guest_btrfs_reclaim_script
from imbue.mngr_imbue_cloud.slices.gen2_scripts.guest import render_guest_container_meminfo_publisher_script
from imbue.mngr_imbue_cloud.slices.gen2_scripts.guest import render_guest_container_memory_script
from imbue.mngr_imbue_cloud.slices.gen2_scripts.guest import render_guest_data_disk_selection_lines
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import GEN2_MAC_PLACEHOLDER
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import GEN2_ORDINAL_PLACEHOLDER
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import GEN2_VM_IP_PLACEHOLDER


def _parse_user_data(user_data: str) -> dict[str, Any]:
    """The cloud-config mapping cloud-init will see for a rendered NoCloud ``user-data``."""
    return yaml.safe_load(user_data)


def test_user_data_installs_the_pinned_host_key_and_never_regenerates() -> None:
    user_data = build_qemu_slice_user_data(
        host_dir="/home/user/.mngr",
        host_private_key_pem="-----BEGIN OPENSSH PRIVATE KEY-----\nkey\n-----END OPENSSH PRIVATE KEY-----\n",
        host_public_key_openssh="ssh-ed25519 AAAAhost",
        trusted_user_ca_public_key="ssh-ed25519 AAAAtierca minds-dev-ca",
    )
    assert user_data.startswith("#cloud-config\n")
    parsed = _parse_user_data(user_data)
    # The pre-generated ed25519 key is installed verbatim; no other key type is
    # ever generated, and nothing deletes it on later boots.
    assert parsed["ssh_keys"]["ed25519_public"] == "ssh-ed25519 AAAAhost"
    assert parsed["ssh_genkeytypes"] == ["ed25519"]
    assert parsed["ssh_deletekeys"] is False
    # Management connections share few source addresses (see the renderer docstring).
    sshd_config = parsed["write_files"][0]["content"]
    assert "PerSourcePenalties no" in sshd_config
    assert "MaxStartups 100:30:200" in sshd_config


def test_user_data_trusts_the_tier_ca_for_the_vm_principal_and_needs_no_static_root_key() -> None:
    user_data = build_qemu_slice_user_data(
        host_dir="/home/user/.mngr",
        host_private_key_pem="pem",
        host_public_key_openssh="ssh-ed25519 AAAAhost",
        trusted_user_ca_public_key="ssh-ed25519 AAAAtierca minds-dev-ca",
    )
    parsed = _parse_user_data(user_data)
    # Omitted, not empty: cloud-config's schema rejects an empty list and marks
    # the guest degraded.
    assert parsed["users"] == [{"name": "root"}]
    content_by_path = {entry["path"]: entry["content"] for entry in parsed["write_files"]}
    assert content_by_path["/etc/ssh/mngr_user_ca.pub"] == "ssh-ed25519 AAAAtierca minds-dev-ca\n"
    assert content_by_path["/etc/ssh/sshd_config.d/61-mngr-user-ca.conf"] == (
        "TrustedUserCAKeys /etc/ssh/mngr_user_ca.pub\nAuthorizedPrincipalsFile /etc/ssh/principals/%u\n"
        "PasswordAuthentication no\nKbdInteractiveAuthentication no\n"
    )
    # Only the VM principal opens root: a connector or analytics certificate
    # carries it, an operator one too, but a container-only certificate does not.
    assert content_by_path["/etc/ssh/principals/root"] == "mngr-vm\n"


def test_user_data_installs_the_every_boot_units() -> None:
    user_data = build_qemu_slice_user_data(
        host_dir="/home/user/.mngr",
        host_private_key_pem="pem",
        host_public_key_openssh="ssh-ed25519 AAAAhost",
        trusted_user_ca_public_key="ssh-ed25519 AAAAtierca minds-dev-ca",
    )
    parsed = _parse_user_data(user_data)
    content_by_path = {entry["path"]: entry["content"] for entry in parsed["write_files"]}
    # The data-filesystem grow runs before docker sees the mount and is a
    # no-op until the first-boot script has mounted the disk.
    grow_unit = content_by_path["/etc/systemd/system/mngr-grow-data-fs.service"]
    assert "Before=docker.service" in grow_unit
    grow_script = content_by_path["/usr/local/sbin/mngr-grow-data-fs.sh"]
    assert 'btrfs filesystem resize max "$mount_point"' in grow_script
    # The host quota (everything the agent host writes) is re-derived from
    # the grown filesystem: the disk minus the 4 GiB system reserve.
    assert 'btrfs qgroup limit "$(( fs_bytes - 4 * 1024 * 1024 * 1024 ))" 1/0 "$mount_point"' in grow_script
    # First boot enables quotas, creates both engine roots and containerd's
    # overlayfs snapshotter (where image + container layers live) as a
    # subvolume inside the quota group, and sizes the limit before the engines start.
    firstboot = content_by_path["/usr/local/sbin/mngr-slice-firstboot.sh"]
    assert "btrfs quota enable --simple /mnt/mngr-data" in firstboot
    assert "btrfs subvolume create /mnt/mngr-data/docker" in firstboot
    assert "/mnt/mngr-data/containerd/io.containerd.snapshotter.v1.overlayfs" in firstboot
    assert "/mnt/mngr-data/containerd/io.containerd.content.v1.content" in firstboot
    assert 'btrfs subvolume create -i 1/0 "$quota_subvolume"' in firstboot
    assert firstboot.index("/usr/local/sbin/mngr-grow-data-fs.sh") < firstboot.index(
        "systemctl restart containerd docker"
    )
    # Both engines are stopped and their stray root-filesystem roots removed before
    # the data disk is mounted over them, and (re)started only once the disk is up.
    assert firstboot.index("systemctl stop docker.socket docker.service containerd.service") < firstboot.index(
        "mkfs.btrfs -f -L"
    )
    assert firstboot.index("rm -rf /mnt/mngr-data/docker /mnt/mngr-data/containerd") < firstboot.index(
        "mkfs.btrfs -f -L"
    )
    assert "for mount_point in /mnt/mngr-data; do" in grow_script
    # A transplanted data disk carries a partition table, which the qcow2
    # grow leaves untouched -- the partition must grow before the filesystem.
    assert 'growpart "/dev/$parent_disk" "$partition_number"' in grow_script
    # The container-memory reconciler runs after dockerd and before the
    # workspace's autostart, so the container starts under the cap it sets.
    memory_unit = content_by_path["/etc/systemd/system/mngr-reconcile-container-memory.service"]
    assert "After=docker.service" in memory_unit
    assert "Before=minds-autostart.service" in memory_unit
    assert "/usr/local/sbin/mngr-reconcile-container-memory.sh" in content_by_path
    # The meminfo publisher is a long-running service that docker's restarts do not end.
    publisher_unit = content_by_path["/etc/systemd/system/mngr-publish-container-meminfo.service"]
    assert "Restart=always" in publisher_unit
    assert "/usr/local/sbin/mngr-publish-container-meminfo.pl" in content_by_path
    # The reclaim oneshot stays active once run, which is what an install's probe reads.
    reclaim_unit = content_by_path["/etc/systemd/system/mngr-btrfs-reclaim.service"]
    assert "RemainAfterExit=yes" in reclaim_unit
    assert "/usr/local/sbin/mngr-btrfs-reclaim.sh" in content_by_path
    # Every unit is enabled and first-run by cloud-init, after the first-boot
    # script has mounted the data disk the reclaim oneshot acts on.
    enable_command = " ".join(parsed["runcmd"][-1])
    assert (
        "systemctl enable --now mngr-grow-data-fs.service mngr-reconcile-container-memory.service "
        "mngr-publish-container-meminfo.service mngr-btrfs-reclaim.service" in enable_command
    )
    assert parsed["runcmd"][0] == ["bash", "/usr/local/sbin/mngr-slice-firstboot.sh"]


_FIRSTBOOT_PACKAGE_TOOLS = ("tmux", "git", "jq", "rsync", "curl", "xxd", "flock", "mkfs.btrfs", "inotifywait")


def _run_firstboot_package_block(
    tmp_path: Path, apt_get_exit_code: int
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the first-boot package steps on a guest that already has every package; returns the run and its apt-get calls.

    The surrounding script cannot run in a test (mkfs, mount, systemctl), so the
    block is sliced out and run verbatim, with the two absolute paths it probes
    redirected into ``tmp_path`` and every tool it probes for stubbed as present.
    """
    user_data = build_qemu_slice_user_data(
        host_dir="/home/user/.mngr",
        host_private_key_pem="pem",
        host_public_key_openssh="ssh-ed25519 AAAAhost",
        trusted_user_ca_public_key="ssh-ed25519 AAAAtierca minds-dev-ca",
    )
    content_by_path = {entry["path"]: entry["content"] for entry in _parse_user_data(user_data)["write_files"]}
    firstboot = content_by_path["/usr/local/sbin/mngr-slice-firstboot.sh"]
    end_marker = 'the VM keeps its staged CA bundle" >&2\nfi\n'
    block = firstboot[firstboot.index('PKGS_TO_INSTALL=""') : firstboot.index(end_marker) + len(end_marker)]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in _FIRSTBOOT_PACKAGE_TOOLS:
        (bin_dir / tool).write_text("#!/bin/sh\n")
        (bin_dir / tool).chmod(0o755)
    apt_calls = tmp_path / "apt-calls"
    (bin_dir / "apt-get").write_text(f'#!/bin/sh\necho "$*" >> "{apt_calls}"\nexit {apt_get_exit_code}\n')
    (bin_dir / "apt-get").chmod(0o755)
    sshd = tmp_path / "sshd"
    sshd.write_text("#!/bin/sh\n")
    sshd.chmod(0o755)
    ca_bundle = tmp_path / "ca-certificates.crt"
    ca_bundle.write_text("bundle\n")
    block = block.replace("/usr/sbin/sshd", str(sshd)).replace("/etc/ssl/certs/ca-certificates.crt", str(ca_bundle))
    result = subprocess.run(
        [
            "bash",
            "-c",
            'set -eu -o pipefail\napt_get_retry() { apt-get "$@"; }\n' + block + "echo FIRSTBOOT_CONTINUED\n",
        ],
        capture_output=True,
        text=True,
        env={"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"},
    )
    return result, apt_calls.read_text().splitlines() if apt_calls.exists() else []


def test_firstboot_upgrades_ca_certificates_even_when_every_package_is_present(tmp_path: Path) -> None:
    # A staged image already carries ca-certificates, so an install-if-missing
    # step alone would leave a VM on the bundle it was staged with.
    result, apt_calls = _run_firstboot_package_block(tmp_path, apt_get_exit_code=0)

    assert result.returncode == 0, result.stderr
    assert apt_calls == ["update -qq", "install -y -qq --only-upgrade ca-certificates"]


def test_firstboot_continues_when_the_ca_certificates_upgrade_fails(tmp_path: Path) -> None:
    result, apt_calls = _run_firstboot_package_block(tmp_path, apt_get_exit_code=100)

    assert result.returncode == 0, result.stderr
    assert "FIRSTBOOT_CONTINUED" in result.stdout
    assert "could not upgrade ca-certificates" in result.stderr
    assert apt_calls == ["update -qq"]


def test_meta_data_has_a_stable_instance_id_and_a_valid_hostname() -> None:
    # The stable instance-id is the load-bearing difference from lima: cloud-init
    # must never replay on later boots. Underscored env names must still yield a
    # valid hostname.
    assert build_qemu_slice_meta_data("mngr-slice-dev-a_b-abc123") == snapshot(
        "instance-id: mngr-slice-dev-a_b-abc123\nlocal-hostname: mngr-slice-dev-a-b-abc123\n"
    )


def test_cidata_files_are_keyed_by_the_names_the_meta_tar_carries() -> None:
    cidata = Gen2SliceCidata(user_data="u", meta_data="m", network_config="n")
    # The supplied-cidata reserve writes exactly the files the meta-tar reserve
    # copies, in the same order.
    assert tuple(cidata.content_by_file_name()) == GEN2_CIDATA_FILE_NAMES
    assert tuple(cidata.content_by_file_name().values()) == ("u", "m", "n")


def test_network_config_is_placement_free_dhcp_on_the_single_virtio_nic() -> None:
    network_config = build_qemu_slice_network_config()
    parsed = yaml.safe_load(network_config)
    (nic,) = parsed["ethernets"].values()
    # The NIC is matched by driver, never by MAC: the MAC is ordinal-derived
    # and changes when a restore lands on another ordinal, while this file is
    # copied verbatim from the artifact.
    assert nic["match"] == {"driver": "virtio_net"}
    assert nic["dhcp4"] is True
    # No address, route, or resolver is baked in -- the box's DHCP server on
    # the tap supplies them per placement. No rename either: a set-name never
    # took effect on the trixie guest and left the NIC unconfigured.
    assert "addresses" not in nic
    assert "routes" not in nic
    assert "nameservers" not in nic
    assert "set-name" not in nic
    for placeholder in (GEN2_MAC_PLACEHOLDER, GEN2_VM_IP_PLACEHOLDER, GEN2_ORDINAL_PLACEHOLDER):
        assert placeholder not in network_config
    assert network_config == snapshot(
        "version: 2\nethernets:\n  slice-nic:\n    match:\n      driver: virtio_net\n    dhcp4: true\n"
    )


def _write_lsblk_stub(bin_dir: Path, *, disks: Mapping[str, tuple[str, str]]) -> None:
    """A stub lsblk answering the exact queries the disk selection issues.

    ``disks`` maps a device name to its ``(RO, FSTYPE)`` columns; the root
    filesystem is always ``/dev/vda1`` on ``vda``.
    """
    ro_cases = "\n".join(f'    "-dn -o RO /dev/{name}") echo "{ro}" ;;' for name, (ro, _) in disks.items())
    fstype_cases = "\n".join(
        f'    "-dn -o FSTYPE /dev/{name}") echo "{fstype}" ;;' for name, (_, fstype) in disks.items()
    )
    table = "\n".join(f"{name} disk" for name in disks)
    stub = bin_dir / "lsblk"
    stub.write_text(
        "#!/bin/bash\n"
        'case "$*" in\n'
        '    "-no PKNAME /dev/vda1") echo vda ;;\n'
        f'    "-dn -o NAME,TYPE") printf \'%s\\n\' "{table}" ;;\n'
        f"{ro_cases}\n"
        f"{fstype_cases}\n"
        '    *) echo "unexpected lsblk args: $*" >&2; exit 99 ;;\n'
        "esac\n"
    )
    stub.chmod(0o755)


def _run_data_disk_selection(bin_dir: Path, *, labeled_device: str | None) -> subprocess.CompletedProcess[str]:
    findmnt = bin_dir / "findmnt"
    findmnt.write_text("#!/bin/bash\necho /dev/vda1\n")
    findmnt.chmod(0o755)
    blkid = bin_dir / "blkid"
    blkid_body = f"echo {labeled_device}\n" if labeled_device else "exit 2\n"
    blkid.write_text(f"#!/bin/bash\n{blkid_body}")
    blkid.chmod(0o755)
    probe = "set -eu -o pipefail\n" + render_guest_data_disk_selection_lines() + 'echo "SELECTED=$DATA_DEV"\n'
    return subprocess.run(
        ["bash", "-c", probe],
        capture_output=True,
        text=True,
        env={"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"},
    )


def test_data_disk_selection_skips_the_read_only_cidata_disk(tmp_path: Path) -> None:
    # The guest's device table with the cidata ISO as a virtio-blk disk: the
    # root disk, the blank data disk, and the read-only iso9660 cidata (which
    # a "first non-root disk" rule would have picked and mkfs'd).
    _write_lsblk_stub(tmp_path, disks={"vda": ("0", ""), "vdc": ("1", "iso9660"), "vdb": ("0", "")})
    result = _run_data_disk_selection(tmp_path, labeled_device=None)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "SELECTED=/dev/vdb"


def test_data_disk_selection_prefers_the_labeled_filesystem(tmp_path: Path) -> None:
    # A restored (already formatted) data disk is found by its label without
    # consulting the device table at all.
    _write_lsblk_stub(tmp_path, disks={"vda": ("0", "")})
    result = _run_data_disk_selection(tmp_path, labeled_device="/dev/vdb")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "SELECTED=/dev/vdb"


def test_data_disk_selection_refuses_when_only_formatted_or_read_only_disks_remain(tmp_path: Path) -> None:
    # A writable disk that already carries a foreign filesystem is never
    # formatted over, and the read-only cidata never qualifies.
    _write_lsblk_stub(tmp_path, disks={"vda": ("0", ""), "vdb": ("0", "ext4"), "vdc": ("1", "iso9660")})
    result = _run_data_disk_selection(tmp_path, labeled_device=None)
    assert result.returncode == 1
    assert "no blank writable data disk" in result.stderr
    assert "SELECTED=" not in result.stdout


# A stub docker for the reconciler: containers described by files in
# $FAKE_DOCKER_DIR (<id>.memory holds HostConfig.Memory, <id>.running is
# "true"/"false"); every call is appended to $FAKE_DOCKER_DIR/calls.
_RECONCILER_FAKE_DOCKER = """\
#!/bin/bash
echo "$*" >> "$FAKE_DOCKER_DIR/calls"
case "$1" in
    info) exit 0 ;;
    ps) for f in "$FAKE_DOCKER_DIR"/*.memory; do basename "$f" .memory; done ;;
    inspect)
        case "$3" in
            "{{.HostConfig.Memory}}") cat "$FAKE_DOCKER_DIR/$4.memory" ;;
            "{{.State.Running}}") cat "$FAKE_DOCKER_DIR/$4.running" ;;
            *) exit 99 ;;
        esac ;;
    update) echo "$6" ;;
    restart) echo "$2" ;;
    *) exit 99 ;;
esac
"""


def _run_reconciler(tmp_path: Path, container_memory_by_id: Mapping[str, tuple[int, bool]]) -> list[str]:
    """Run the rendered reconciler on a VM showing 7439 MiB; returns the docker calls it made."""
    docker_dir = tmp_path / "docker"
    docker_dir.mkdir()
    for container_id, (memory_bytes, is_running) in container_memory_by_id.items():
        (docker_dir / f"{container_id}.memory").write_text(f"{memory_bytes}\n")
        (docker_dir / f"{container_id}.running").write_text("true\n" if is_running else "false\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(_RECONCILER_FAKE_DOCKER)
    (bin_dir / "docker").chmod(0o755)
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:        7617536 kB\nMemFree:          812344 kB\n")
    script = tmp_path / "reconcile.sh"
    script.write_text(render_guest_container_memory_script(str(meminfo)))
    result = subprocess.run(
        ["bash", str(script)],
        capture_output=True,
        text=True,
        env={"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}", "FAKE_DOCKER_DIR": str(docker_dir)},
    )
    assert result.returncode == 0, result.stderr
    return (docker_dir / "calls").read_text().splitlines()


_RECONCILED_CAP_BYTES = (7439 - 1024) * 1024 * 1024


def test_reconciler_restarts_a_running_container_onto_its_new_cap(tmp_path: Path) -> None:
    # A running gVisor sandbox keeps the MemTotal it read at start, so updating
    # its cgroup alone would leave it believing in memory it no longer has.
    calls = _run_reconciler(tmp_path, {"c0ffee": (6656 * 1024 * 1024, True)})
    assert "update --memory 6415m --memory-swap 6415m c0ffee" in calls
    assert calls.index("update --memory 6415m --memory-swap 6415m c0ffee") < calls.index("restart c0ffee")


def test_reconciler_only_updates_a_stopped_container(tmp_path: Path) -> None:
    # A stopped container starts under the new cap anyway: no restart.
    calls = _run_reconciler(tmp_path, {"c0ffee": (6656 * 1024 * 1024, False)})
    assert "update --memory 6415m --memory-swap 6415m c0ffee" in calls
    assert not any(call.startswith("restart") for call in calls)


def test_reconciler_leaves_a_container_already_on_the_cap_alone(tmp_path: Path) -> None:
    calls = _run_reconciler(tmp_path, {"c0ffee": (_RECONCILED_CAP_BYTES, True)})
    assert not any(call.startswith(("update", "restart")) for call in calls)


def _make_btrfs_filesystem_with_reclaim_settings(btrfs_sysfs_root: Path, label: str) -> Path:
    """A btrfs sysfs directory carrying ``label`` with both reclaim settings off; returns its data allocation dir."""
    filesystem_dir = btrfs_sysfs_root / uuid4().hex
    allocation_dir = filesystem_dir / "allocation" / "data"
    allocation_dir.mkdir(parents=True)
    (filesystem_dir / "label").write_text(f"{label}\n")
    for setting in ("dynamic_reclaim", "periodic_reclaim"):
        (allocation_dir / setting).write_text("0\n")
    return allocation_dir


def _run_reclaim_script(tmp_path: Path, kernel_release: str) -> subprocess.CompletedProcess[str]:
    kernel_release_file = tmp_path / "osrelease"
    kernel_release_file.write_text(f"{kernel_release}\n")
    script = tmp_path / "reclaim.sh"
    script.write_text(render_guest_btrfs_reclaim_script(str(kernel_release_file), str(tmp_path / "sysfs-btrfs")))
    return subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=30)


def _reclaim_settings(allocation_dir: Path) -> tuple[str, str]:
    return (
        (allocation_dir / "dynamic_reclaim").read_text().strip(),
        (allocation_dir / "periodic_reclaim").read_text().strip(),
    )


@pytest.mark.parametrize(
    ("kernel_release", "expected_settings"),
    [
        ("6.12.115rc1-cloud-amd64", ("0", "0")),
        ("6.12.113+deb13-cloud-amd64", ("0", "0")),
        ("6.12.114+deb13-cloud-amd64", ("1", "1")),
        ("6.12.115+deb13.1-cloud-amd64", ("1", "1")),
        ("6.11.9-cloud-amd64", ("0", "0")),
        ("6.17.13+deb13-cloud-amd64", ("0", "0")),
        ("6.18.13+deb13-cloud-amd64", ("0", "0")),
        ("6.18.14+deb13-cloud-amd64", ("1", "1")),
        ("7.0-cloud-amd64", ("1", "1")),
        ("7.2.12+bpo-cloud-amd64", ("1", "1")),
    ],
)
def test_reclaim_oneshot_turns_on_data_reclaim_only_on_a_kernel_carrying_the_chunk_gap_fix(
    tmp_path: Path, kernel_release: str, expected_settings: tuple[str, str]
) -> None:
    data_allocation_dir = _make_btrfs_filesystem_with_reclaim_settings(tmp_path / "sysfs-btrfs", "mngr-data")

    result = _run_reclaim_script(tmp_path, kernel_release)

    assert result.returncode == 0, result.stderr
    assert _reclaim_settings(data_allocation_dir) == expected_settings


def test_reclaim_oneshot_touches_only_the_data_filesystem(tmp_path: Path) -> None:
    other_allocation_dir = _make_btrfs_filesystem_with_reclaim_settings(tmp_path / "sysfs-btrfs", "other-fs")
    data_allocation_dir = _make_btrfs_filesystem_with_reclaim_settings(tmp_path / "sysfs-btrfs", "mngr-data")

    result = _run_reclaim_script(tmp_path, "6.12.116+deb13-cloud-amd64")

    assert result.returncode == 0, result.stderr
    assert _reclaim_settings(data_allocation_dir) == ("1", "1")
    assert _reclaim_settings(other_allocation_dir) == ("0", "0")


def test_reclaim_oneshot_succeeds_with_no_data_filesystem_mounted(tmp_path: Path) -> None:
    (tmp_path / "sysfs-btrfs").mkdir()

    result = _run_reclaim_script(tmp_path, "6.12.116+deb13-cloud-amd64")

    assert result.returncode == 0, result.stderr
    assert "no mounted mngr-data filesystem" in result.stdout


def test_reclaim_oneshot_fails_when_the_kernel_refuses_the_setting(tmp_path: Path) -> None:
    # A failed unit is what an install's probe and rollback key on.
    data_allocation_dir = _make_btrfs_filesystem_with_reclaim_settings(tmp_path / "sysfs-btrfs", "mngr-data")
    (data_allocation_dir / "periodic_reclaim").unlink()
    (data_allocation_dir / "periodic_reclaim").mkdir()

    result = _run_reclaim_script(tmp_path, "6.12.116+deb13-cloud-amd64")

    assert result.returncode != 0


# A stub docker for the publisher, logging each call: one running labeled
# container whose /mngr-vol volume's bind device is $FAKE_VOLUME_DIR.
_PUBLISHER_FAKE_DOCKER = """\
#!/bin/bash
echo "$1" >> "$FAKE_DOCKER_LOG"
case "$1" in
    ps) echo "$FAKE_CONTAINER_ID" ;;
    inspect) echo mngr-host-vol-feed ;;
    volume) echo "$FAKE_VOLUME_DIR" ;;
    *) exit 99 ;;
esac
"""


_MIB = 1024 * 1024
_RESERVE_MIB = CONTAINER_MEMORY_HEADROOM_RESERVE_BYTES // _MIB
_GIB = 1024 * _MIB
_CONTAINER_ID = "d0d0" * 16


def _limited_container(tmp_path: Path, *, usage_mib: int = 6000, stat: str = "") -> tuple[Path, Path]:
    """Write the container's cgroup (6415 MiB limit) and make its empty volume directory; return both."""
    cgroup_parent = tmp_path / "cgroup"
    volume_dir = tmp_path / "volume"
    volume_dir.mkdir()
    _write_container_cgroup(cgroup_parent, limit=str(6415 * _MIB), usage=usage_mib * _MIB, stat=stat)
    return cgroup_parent, volume_dir


def _slot_files(volume_dir: Path) -> list[Path]:
    return [volume_dir / ".host-meminfo.slot0", volume_dir / ".host-meminfo.slot1"]


def _write_container_cgroup(cgroup_parent: Path, *, limit: str, usage: int, stat: str) -> None:
    cgroup_dir = cgroup_parent / f"docker-{_CONTAINER_ID}.scope"
    cgroup_dir.mkdir(parents=True, exist_ok=True)
    (cgroup_dir / "memory.max").write_text(f"{limit}\n")
    (cgroup_dir / "memory.current").write_text(f"{usage}\n")
    (cgroup_dir / "memory.stat").write_text(stat)


_MEMINFO_KEYS = frozenset({"MemTotal", "MemAvailable", "Timestamp"})
_DISKINFO_KEYS = frozenset({"QuotaLimitBytes", "QuotaUsedBytes", "Timestamp"})


def _parse_published(text: str, keys: frozenset[str]) -> dict[str, int] | None:
    fields = {line.split()[0].rstrip(":"): int(line.split()[1]) for line in text.splitlines()}
    return fields if keys <= fields.keys() else None


def _published_or_none(target: Path, keys: frozenset[str]) -> dict[str, int] | None:
    if not target.is_file() or target.is_symlink():
        return None
    return _parse_published(target.read_text(), keys)


def _read_published(target: Path, keys: frozenset[str], timeout_seconds: float) -> dict[str, int]:
    fields, _, _ = poll_for_value(lambda: _published_or_none(target, keys), timeout_seconds, poll_interval=0.05)
    assert fields is not None, f"the publisher wrote no complete {target} within {timeout_seconds}s"
    return fields


def _volume_holds_only_the_published_files(volume_dir: Path) -> bool:
    # Polled while the publisher runs: each round briefly adds a link it then
    # removes, so only one it leaves behind keeps this false.
    return sorted(path.name for path in volume_dir.iterdir()) == [
        ".host-meminfo",
        ".host-meminfo.slot0",
        ".host-meminfo.slot1",
    ]


def _has_left_the_unchanged_file(target: Path, file_descriptor: int, content: bytes) -> bool:
    """Whether ``target`` names another file than the one open as ``file_descriptor``, failing if that one changed first."""
    if target.stat().st_ino != os.fstat(file_descriptor).st_ino:
        return True
    assert os.pread(file_descriptor, 4096, 0) == content, f"{target} was rewritten in place"
    return False


@contextmanager
def _running_publisher(
    tmp_path: Path, cgroup_parent: Path, volume_dir: Path, *, btrfs_sysfs_root: Path | None = None
) -> Generator[Path, None, None]:
    """Run the rendered publisher against one fake container until the block exits, yielding its docker call log.

    Its PATH holds only the fake docker, so any other program it tried to start would fail.
    Without ``btrfs_sysfs_root`` the VM has no btrfs filesystem.
    """
    if btrfs_sysfs_root is None:
        btrfs_sysfs_root = tmp_path / "no-btrfs"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(_PUBLISHER_FAKE_DOCKER)
    (bin_dir / "docker").chmod(0o755)
    docker_log = tmp_path / "docker-calls.log"
    docker_log.touch()
    script = tmp_path / "publish.pl"
    script.write_text(render_guest_container_meminfo_publisher_script(str(cgroup_parent), str(btrfs_sysfs_root)))
    script.chmod(0o755)
    env = {
        "PATH": str(bin_dir),
        "FAKE_CONTAINER_ID": _CONTAINER_ID,
        "FAKE_VOLUME_DIR": str(volume_dir),
        "FAKE_DOCKER_LOG": str(docker_log),
    }
    publisher = subprocess.Popen([str(script)], env=env, stderr=subprocess.PIPE, text=True)
    try:
        yield docker_log
        exit_code = publisher.poll()
    finally:
        publisher.kill()
        _, stderr = publisher.communicate(timeout=10)
    assert exit_code is None, f"the publisher exited with {exit_code}: {stderr}"


def test_meminfo_publisher_reports_the_cgroup_limit_and_freeable_headroom_less_the_reserve(tmp_path: Path) -> None:
    # 6415 MiB limit, 5000 MiB used, of which the kernel can free the 600 MiB of
    # file cache on either list and the 150 MiB of reclaimable slab. The shmem
    # gVisor keeps the sandbox's memory in is not freeable.
    cgroup_parent, volume_dir = _limited_container(
        tmp_path,
        usage_mib=5000,
        stat=(
            f"anon {400 * _MIB}\nfile {4300 * _MIB}\nshmem {3700 * _MIB}\n"
            f"active_file {400 * _MIB}\ninactive_file {200 * _MIB}\nslab_reclaimable {150 * _MIB}\n"
        ),
    )
    with _running_publisher(tmp_path, cgroup_parent, volume_dir):
        before = int(time.time())
        published = _read_published(volume_dir / ".host-meminfo", _MEMINFO_KEYS, timeout_seconds=10)
        assert published["MemTotal"] == 6415 * 1024
        assert published["MemAvailable"] == (6415 - 5000 + 400 + 200 + 150 - _RESERVE_MIB) * 1024
        assert before - 1 <= published["Timestamp"] <= int(time.time()) + 1

        # Removing the limit withdraws the file rather than reporting a made-up one.
        (cgroup_parent / f"docker-{_CONTAINER_ID}.scope" / "memory.max").write_text("max\n")
        assert poll_until(lambda: not any(volume_dir.iterdir()), timeout=10, poll_interval=0.05)


def test_meminfo_publisher_reports_no_headroom_when_less_than_the_reserve_is_freeable(tmp_path: Path) -> None:
    # A cgroup at its limit whose file cache is nearly gone, with slab the kernel
    # has not freed: what a sandbox held when the kernel killed it.
    cgroup_parent, volume_dir = _limited_container(
        tmp_path,
        usage_mib=6415,
        stat=f"active_file {20 * _MIB}\ninactive_file {30 * _MIB}\nslab_reclaimable {300 * _MIB}\n",
    )
    with _running_publisher(tmp_path, cgroup_parent, volume_dir):
        published = _read_published(volume_dir / ".host-meminfo", _MEMINFO_KEYS, timeout_seconds=10)
        assert published["MemAvailable"] == 0


def test_meminfo_publisher_never_writes_through_a_symlink_the_container_planted(tmp_path: Path) -> None:
    # The publisher is VM root and the volume is the container's: a planted
    # symlink must not steer its write onto a VM file or into a VM directory.
    cgroup_parent, volume_dir = _limited_container(tmp_path)
    vm_file = tmp_path / "vm-file"
    vm_file.write_text("owned by VM root\n")
    vm_dir = tmp_path / "vm-dir"
    vm_dir.mkdir()
    (volume_dir / ".host-meminfo.tmp").symlink_to(vm_file)
    target = volume_dir / ".host-meminfo"
    target.symlink_to(vm_dir)

    with _running_publisher(tmp_path, cgroup_parent, volume_dir):
        published = _read_published(target, _MEMINFO_KEYS, timeout_seconds=10)
        # Once its slot files exist the publisher writes them in place, which a
        # file of exactly the published length would accept if the open followed links.
        vm_file_of_published_length = tmp_path / "vm-file-of-published-length"
        vm_content_of_published_length = "v" * len(target.read_bytes())
        vm_file_of_published_length.write_text(vm_content_of_published_length)
        slots = _slot_files(volume_dir)
        for slot in slots:
            planted = volume_dir / f"planted-{slot.name}"
            planted.symlink_to(vm_file_of_published_length)
            os.replace(planted, slot)
        assert poll_until(
            lambda: all(not slot.is_symlink() and slot.is_file() for slot in slots), timeout=10, poll_interval=0.05
        )

    assert published["MemTotal"] == 6415 * 1024
    assert vm_file.read_text() == "owned by VM root\n"
    assert list(vm_dir.iterdir()) == []
    assert vm_file_of_published_length.read_text() == vm_content_of_published_length


def test_meminfo_publisher_replaces_a_fifo_the_container_planted(tmp_path: Path) -> None:
    # Opening a FIFO nobody reads would block, and one publisher loop serves
    # every container on the VM.
    cgroup_parent, volume_dir = _limited_container(tmp_path)
    target = volume_dir / ".host-meminfo"

    with _running_publisher(tmp_path, cgroup_parent, volume_dir):
        _read_published(target, _MEMINFO_KEYS, timeout_seconds=10)
        slots = _slot_files(volume_dir)
        for slot in slots:
            planted = volume_dir / f"planted-fifo-{slot.name}"
            os.mkfifo(planted)
            os.replace(planted, slot)
        assert poll_until(lambda: all(slot.is_file() for slot in slots), timeout=10, poll_interval=0.05)
        assert _published_or_none(target, _MEMINFO_KEYS) is not None


def test_meminfo_publisher_alternates_between_two_slot_files_it_rewrites_in_place(tmp_path: Path) -> None:
    # gVisor keeps an entry for every distinct inode the sandbox sees, for its
    # whole lifetime, so rewrites must reuse the same two files.
    cgroup_parent, volume_dir = _limited_container(tmp_path)
    target = volume_dir / ".host-meminfo"
    slots = _slot_files(volume_dir)

    with _running_publisher(tmp_path, cgroup_parent, volume_dir):
        _read_published(target, _MEMINFO_KEYS, timeout_seconds=10)
        assert poll_until(lambda: all(slot.is_file() for slot in slots), timeout=10, poll_interval=0.05)
        # Holding both slots open keeps their inodes from being freed and their
        # numbers handed to a replacement, so only an in-place rewrite of each
        # can show the new figure through these descriptors.
        slot_files = [os.open(slot, os.O_RDONLY) for slot in slots]
        try:
            _write_container_cgroup(cgroup_parent, limit=str(6415 * _MIB), usage=5000 * _MIB, stat="")
            assert poll_until(
                lambda: all(
                    (_parse_published(os.pread(slot_file, 4096, 0).decode(), _MEMINFO_KEYS) or {}).get("MemAvailable")
                    == (6415 - 5000 - _RESERVE_MIB) * 1024
                    for slot_file in slot_files
                ),
                timeout=10,
                poll_interval=0.05,
            )
            slot_inodes = {os.fstat(slot_file).st_ino for slot_file in slot_files}
            assert len(slot_inodes) == 2
            assert {slot.stat().st_ino for slot in slots} == slot_inodes
            # A reader never opens a file mid-rewrite: the published name moves
            # between the slots rather than being written itself.
            seen_target_inodes: set[int] = set()
            assert poll_until(
                lambda: seen_target_inodes.add(target.stat().st_ino) or seen_target_inodes == slot_inodes,
                timeout=10,
                poll_interval=0.05,
            )
        finally:
            for slot_file in slot_files:
                os.close(slot_file)
        assert poll_until(lambda: _volume_holds_only_the_published_files(volume_dir), timeout=10, poll_interval=0.05)


def test_meminfo_publisher_starting_over_never_rewrites_the_slot_the_published_name_points_at(
    tmp_path: Path,
) -> None:
    # A previous run left the published name on slot0. Rewriting slot0 in place
    # would let a reader catch it half-written, and renaming a link to it onto
    # the name, already that file, would do nothing and leave the link behind.
    cgroup_parent, volume_dir = _limited_container(tmp_path)
    target = volume_dir / ".host-meminfo"
    slot0 = _slot_files(volume_dir)[0]
    slot0.write_text(f"MemTotal: {1:15d} kB\nMemAvailable: {1:15d} kB\nTimestamp: {1:15d}\n")
    os.link(slot0, target)
    # Held open, so its inode number cannot be handed to another file.
    previous_slot = os.open(slot0, os.O_RDONLY)
    try:
        previous_content = os.pread(previous_slot, 4096, 0)
        with _running_publisher(tmp_path, cgroup_parent, volume_dir):
            assert poll_until(
                lambda: _has_left_the_unchanged_file(target, previous_slot, previous_content),
                timeout=10,
                poll_interval=0.01,
            )
            assert poll_until(
                lambda: (_published_or_none(target, _MEMINFO_KEYS) or {}).get("MemTotal") == 6415 * 1024,
                timeout=10,
                poll_interval=0.05,
            )
            assert poll_until(
                lambda: _volume_holds_only_the_published_files(volume_dir), timeout=10, poll_interval=0.05
            )
    finally:
        os.close(previous_slot)


def test_meminfo_publisher_replaces_a_leftover_file_of_another_length_whole(tmp_path: Path) -> None:
    # A slot in an older, longer format must not keep its tail under an in-place write.
    cgroup_parent, volume_dir = _limited_container(tmp_path)
    target = volume_dir / ".host-meminfo"
    slots = _slot_files(volume_dir)
    for path in [target, *slots]:
        path.write_text("MemTotal: 1 kB\nMemAvailable: 1 kB\nTimestamp: 1\n" + "leftover tail 48213\n" * 20)

    with _running_publisher(tmp_path, cgroup_parent, volume_dir):
        assert poll_until(
            lambda: all(len(path.read_text().splitlines()) == 3 for path in [target, *slots]),
            timeout=10,
            poll_interval=0.05,
        )
        published = _read_published(target, _MEMINFO_KEYS, timeout_seconds=10)

    assert published["MemTotal"] == 6415 * 1024


@pytest.mark.flaky
def test_meminfo_publisher_starts_no_process_between_container_lookups(tmp_path: Path) -> None:
    # It rewrites the file four times a second on every VM, so each rewrite
    # must cost no process start; only a lookup (every 10 s) runs docker. The
    # disk figures come from sysfs, so they start none either.
    cgroup_parent, volume_dir = _limited_container(tmp_path)
    btrfs_sysfs_root = tmp_path / "btrfs"
    _write_btrfs_quota(btrfs_sysfs_root, "mngr-data", limit_flags=1, max_referenced=44 * _GIB, referenced=25 * _GIB)
    target = volume_dir / ".host-meminfo"
    diskinfo = volume_dir / ".host-diskinfo"

    # Each file that reappears after a removal is a fresh rewrite. (Distinct
    # inodes would not show it: ext4 hands the replaced file's inode to the next.)
    with _running_publisher(tmp_path, cgroup_parent, volume_dir, btrfs_sysfs_root=btrfs_sysfs_root) as docker_log:
        for _ in range(4):
            _read_published(target, _MEMINFO_KEYS, timeout_seconds=10)
            target.unlink()
        for _ in range(2):
            _read_published(diskinfo, _DISKINFO_KEYS, timeout_seconds=10)
            diskinfo.unlink()

    assert docker_log.read_text().split() == ["ps", "inspect", "volume"]


def _write_btrfs_quota(
    btrfs_sysfs_root: Path,
    label: str,
    *,
    limit_flags: int,
    max_referenced: int,
    referenced: int,
    filesystem_uuid: str | None = None,
) -> Path:
    """Write one btrfs filesystem's sysfs label and host quota group (as the kernel shows them); return the group's directory."""
    filesystem_dir = btrfs_sysfs_root / (filesystem_uuid or uuid4().hex)
    quota_dir = filesystem_dir / "qgroups" / "1_0"
    quota_dir.mkdir(parents=True)
    (filesystem_dir / "label").write_text(f"{label}\n")
    (quota_dir / "limit_flags").write_text(f"{limit_flags}\n")
    (quota_dir / "max_referenced").write_text(f"{max_referenced}\n")
    (quota_dir / "referenced").write_text(f"{referenced}\n")
    return quota_dir


def test_diskinfo_publisher_reports_the_data_filesystem_host_quota(tmp_path: Path) -> None:
    # Another btrfs filesystem on the VM must not be mistaken for the data disk;
    # its UUID sorts first, so the publisher's (sorted) glob reaches it first.
    cgroup_parent, volume_dir = _limited_container(tmp_path)
    btrfs_sysfs_root = tmp_path / "btrfs"
    _write_btrfs_quota(
        btrfs_sysfs_root,
        "other",
        limit_flags=1,
        max_referenced=9 * _GIB,
        referenced=8 * _GIB,
        filesystem_uuid="0" * 32,
    )
    quota_dir = _write_btrfs_quota(
        btrfs_sysfs_root,
        "mngr-data",
        limit_flags=1,
        max_referenced=44 * _GIB,
        referenced=25 * _GIB,
        filesystem_uuid="f" * 32,
    )
    target = volume_dir / ".host-diskinfo"

    with _running_publisher(tmp_path, cgroup_parent, volume_dir, btrfs_sysfs_root=btrfs_sysfs_root):
        before = int(time.time())
        published = _read_published(target, _DISKINFO_KEYS, timeout_seconds=10)
        assert published["QuotaLimitBytes"] == 44 * _GIB
        assert published["QuotaUsedBytes"] == 25 * _GIB
        assert before - 1 <= published["Timestamp"] <= int(time.time()) + 1

        # Usage the quota group charges later is published as it changes.
        (quota_dir / "referenced").write_text(f"{30 * _GIB}\n")
        assert poll_until(
            lambda: (_published_or_none(target, _DISKINFO_KEYS) or {}).get("QuotaUsedBytes") == 30 * _GIB,
            timeout=10,
            poll_interval=0.05,
        )

        # A limit of zero bytes still limits: every write fails, so it is published.
        (quota_dir / "max_referenced").write_text("0\n")
        assert poll_until(
            lambda: (_published_or_none(target, _DISKINFO_KEYS) or {}).get("QuotaLimitBytes") == 0,
            timeout=10,
            poll_interval=0.05,
        )

        # A quota group with its limit removed limits nothing, so its file is withdrawn.
        (quota_dir / "limit_flags").write_text("0\n")
        assert poll_until(
            lambda: not any(path.name.startswith(".host-diskinfo") for path in volume_dir.iterdir()),
            timeout=10,
            poll_interval=0.05,
        )
        # The memory file is unaffected.
        assert _published_or_none(volume_dir / ".host-meminfo", _MEMINFO_KEYS) is not None


def test_diskinfo_publisher_withdraws_a_file_when_the_vm_has_no_quota_group(tmp_path: Path) -> None:
    # A file left by an earlier run must not outlive the quota it described.
    cgroup_parent, volume_dir = _limited_container(tmp_path)
    btrfs_sysfs_root = tmp_path / "btrfs"
    (btrfs_sysfs_root / uuid4().hex).mkdir(parents=True)
    (next(btrfs_sysfs_root.iterdir()) / "label").write_text("mngr-data\n")
    leftover = volume_dir / ".host-diskinfo"
    leftover.write_text(f"QuotaLimitBytes: {1:20d}\nQuotaUsedBytes: {1:20d}\nTimestamp: {1:15d}\n")

    with _running_publisher(tmp_path, cgroup_parent, volume_dir, btrfs_sysfs_root=btrfs_sysfs_root):
        assert poll_until(lambda: not leftover.exists(), timeout=10, poll_interval=0.05)
        _read_published(volume_dir / ".host-meminfo", _MEMINFO_KEYS, timeout_seconds=10)
