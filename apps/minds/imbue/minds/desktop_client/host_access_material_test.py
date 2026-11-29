from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.hazmat.primitives.asymmetric import rsa

from imbue.minds.desktop_client.host_access_material import HostAccessLayout
from imbue.minds.desktop_client.host_access_material import HostAccessMaterial
from imbue.minds.desktop_client.host_access_material import collect_host_access_material
from imbue.minds.desktop_client.host_access_material import derive_openssh_public_key_line
from imbue.minds.desktop_client.host_access_material import ed25519_public_key_line
from imbue.minds.desktop_client.host_access_material import host_access_paths
from imbue.minds.desktop_client.host_access_material import is_host_access_material_missing_locally
from imbue.minds.desktop_client.host_access_material import layout_for_provider_kind
from imbue.minds.desktop_client.host_access_material import materialize_host_access_material
from imbue.minds.desktop_client.host_access_material import read_per_host_client_public_key
from imbue.minds.desktop_client.host_access_material import read_pinned_machine_host_key
from imbue.minds.desktop_client.testing import generate_test_ssh_private_key
from imbue.mngr.primitives import HostId
from imbue.mngr.providers.host_key_store import HostKeyOrigin
from imbue.mngr.providers.host_key_store import load_host_key_record
from imbue.mngr.providers.host_key_store import pin_host_key
from imbue.mngr_imbue_cloud.providers.adoption import BoundEndpoints
from imbue.mngr_imbue_cloud.providers.adoption import record_bound_endpoints


@pytest.mark.parametrize(
    ("provider_kind", "expected"),
    [
        ("imbue_cloud_3f2a9c1e-5b7d-4a8e-9c0f-1d2e3f4a5b6c", HostAccessLayout.IMBUE_CLOUD),
        ("imbue_cloud_alice-example-com", HostAccessLayout.IMBUE_CLOUD),
        ("aws_" + "0" * 32, HostAccessLayout.VPS),
        ("gcp_" + "1" * 32, HostAccessLayout.VPS),
        ("azure_" + "2" * 32, HostAccessLayout.VPS),
        ("vultr", HostAccessLayout.VPS),
        ("modal_" + "3" * 32, HostAccessLayout.MODAL),
        ("lima", HostAccessLayout.LIMA),
        ("docker", HostAccessLayout.DOCKER),
        ("local", None),
        ("aws", None),
        ("", None),
    ],
)
def test_layout_for_provider_kind(provider_kind: str, expected: HostAccessLayout | None) -> None:
    assert layout_for_provider_kind(provider_kind) is expected


def test_vps_paths_follow_the_per_instance_key_dir(tmp_path: Path) -> None:
    host_id = HostId.generate()
    instance = f"aws_{uuid4().hex}"

    paths = host_access_paths(tmp_path, instance, host_id)

    assert paths is not None
    key_dir = tmp_path / "providers" / "aws" / instance / "keys"
    assert paths.per_host_dir == key_dir / "host_keys" / host_id.get_uuid().hex
    assert paths.pin_store_by_name == {
        "vps_known_hosts": key_dir / "vps_known_hosts",
        "container_known_hosts": key_dir / "container_known_hosts",
    }
    assert paths.agent_key_file_name == "vps_ssh_key"


def test_modal_paths_share_the_vps_shape(tmp_path: Path) -> None:
    host_id = HostId.generate()
    instance = f"modal_{uuid4().hex}"

    paths = host_access_paths(tmp_path, instance, host_id)

    assert paths is not None
    key_dir = tmp_path / "providers" / "modal" / instance / "keys"
    assert paths.per_host_dir == key_dir / "host_keys" / host_id.get_uuid().hex
    assert paths.pin_store_by_name == {"known_hosts": key_dir / "known_hosts"}


def test_imbue_cloud_and_lima_paths_keep_their_per_host_stores(tmp_path: Path) -> None:
    host_id = HostId.generate()
    imbue_cloud_paths = host_access_paths(tmp_path, f"imbue_cloud_{uuid4()}", host_id)
    lima_paths = host_access_paths(tmp_path, "lima", host_id)

    assert imbue_cloud_paths is not None and lima_paths is not None
    assert imbue_cloud_paths.pin_store_by_name == {"known_hosts": imbue_cloud_paths.per_host_dir / "known_hosts"}
    assert imbue_cloud_paths.is_pin_store_per_host
    assert lima_paths.per_host_dir == tmp_path / "providers" / "lima" / "lima" / "keys" / "hosts" / str(host_id)
    assert lima_paths.file_names == (
        "ssh_host_ed25519_key",
        "ssh_host_ed25519_key.pub",
        "root_ssh_key",
        "root_ssh_key.pub",
    )


def test_docker_paths_share_the_modal_shape_and_collect_the_per_host_material(tmp_path: Path) -> None:
    """docker mints per-host client and host keypairs under its instance key dir, exactly like modal."""
    host_id = HostId.generate()
    paths = host_access_paths(tmp_path, "docker", host_id)

    assert paths is not None
    key_dir = tmp_path / "providers" / "docker" / "docker" / "keys"
    assert paths.per_host_dir == key_dir / "host_keys" / host_id.get_uuid().hex
    assert paths.agent_key_file_name == "docker_ssh_key"
    assert paths.pin_store_by_name == {"known_hosts": key_dir / "known_hosts"}
    assert collect_host_access_material(paths) is None
    paths.per_host_dir.mkdir(parents=True)
    (paths.per_host_dir / "docker_ssh_key").write_text(generate_test_ssh_private_key())
    (paths.per_host_dir / "host_key").write_text("DOCKER-HOST-KEY")
    pin_host_key(
        paths.pin_store_by_name["known_hosts"], "127.0.0.1", 2222, "ssh-ed25519 AAAA-c", host_id, HostKeyOrigin.USER
    )

    material = collect_host_access_material(paths)

    assert material is not None
    assert material.layout == "docker"
    # The client key's missing public half is derived; the host key has no derivable half here.
    assert set(material.files) == {"docker_ssh_key", "docker_ssh_key.pub", "host_key"}
    assert material.files["docker_ssh_key.pub"].startswith("ssh-ed25519 ")
    assert material.pins == {"known_hosts": "[127.0.0.1]:2222 ssh-ed25519 AAAA-c\n"}


def test_lima_legacy_root_key_links_are_neither_collected_nor_written_through(tmp_path: Path) -> None:
    """mngr_lima links a healed legacy host's root key slots to the provider-wide key, which must stay off the record."""
    host_id = HostId.generate()
    paths = host_access_paths(tmp_path, "lima", host_id)
    assert paths is not None
    keys_dir = paths.per_host_dir.parent.parent
    paths.per_host_dir.mkdir(parents=True)
    legacy_private = generate_test_ssh_private_key()
    (keys_dir / "root_ssh_key").write_text(legacy_private)
    (keys_dir / "root_ssh_key.pub").write_text("ssh-ed25519 AAAA-legacy")
    for file_name in ("root_ssh_key", "root_ssh_key.pub"):
        (paths.per_host_dir / file_name).symlink_to(Path("..") / ".." / file_name)
    (paths.per_host_dir / "ssh_host_ed25519_key").write_text(generate_test_ssh_private_key())

    material = collect_host_access_material(paths)

    assert material is not None
    assert set(material.files) == {"ssh_host_ed25519_key", "ssh_host_ed25519_key.pub"}

    synced = HostAccessMaterial(layout="lima", files={**material.files, "root_ssh_key": "SYNCED-KEY"}, pins={})
    materialize_host_access_material(paths, synced)

    assert (keys_dir / "root_ssh_key").read_text() == legacy_private
    assert (paths.per_host_dir / "root_ssh_key").is_symlink()


def test_collect_reads_only_the_target_hosts_records_from_a_provider_wide_store(tmp_path: Path) -> None:
    """A vps pin store holds every host's pins; the record must carry only this host's."""
    instance = f"aws_{uuid4().hex}"
    host_id = HostId.generate()
    other_host_id = HostId.generate()
    paths = host_access_paths(tmp_path, instance, host_id)
    assert paths is not None
    paths.per_host_dir.mkdir(parents=True)
    (paths.per_host_dir / "vps_ssh_key").write_text("VPS-KEY")
    (paths.per_host_dir / "vps_ssh_key.pub").write_text("VPS-KEY-PUB")
    (paths.per_host_dir / "container_ssh_key").write_text("CONTAINER-KEY")
    (paths.per_host_dir / "stray_file").write_text("never collected")
    vps_store = paths.pin_store_by_name["vps_known_hosts"]
    container_store = paths.pin_store_by_name["container_known_hosts"]
    pin_host_key(vps_store, "10.0.0.5", 22, "ssh-ed25519 AAAA-vps", host_id, HostKeyOrigin.USER)
    pin_host_key(vps_store, "10.0.0.9", 22, "ssh-ed25519 AAAA-other", other_host_id, HostKeyOrigin.USER)
    pin_host_key(container_store, "10.0.0.5", 2222, "ssh-ed25519 AAAA-container", host_id, HostKeyOrigin.USER)

    material = collect_host_access_material(paths)

    assert material is not None
    assert material.layout == "vps"
    assert material.files == {
        "vps_ssh_key": "VPS-KEY",
        "vps_ssh_key.pub": "VPS-KEY-PUB",
        "container_ssh_key": "CONTAINER-KEY",
    }
    assert material.pins == {
        # The default port renders without the bracket form; the container port keeps it.
        "vps_known_hosts": "10.0.0.5 ssh-ed25519 AAAA-vps\n",
        "container_known_hosts": "[10.0.0.5]:2222 ssh-ed25519 AAAA-container\n",
    }


def test_materialize_lays_the_material_down_and_is_idempotent(tmp_path: Path) -> None:
    instance = f"modal_{uuid4().hex}"
    host_id = HostId.generate()
    paths = host_access_paths(tmp_path, instance, host_id)
    assert paths is not None
    material = HostAccessMaterial(
        layout="modal",
        files={"modal_ssh_key": "MODAL-KEY", "modal_ssh_key.pub": "MODAL-KEY-PUB", "host_key": "HOST-KEY"},
        pins={"known_hosts": "[sandbox.modal.host]:2222 ssh-ed25519 AAAA-sandbox\n"},
    )
    assert is_host_access_material_missing_locally(paths, material)

    assert materialize_host_access_material(paths, material) is True

    assert (paths.per_host_dir / "modal_ssh_key").read_text() == "MODAL-KEY"
    assert oct((paths.per_host_dir / "modal_ssh_key").stat().st_mode & 0o777) == oct(0o600)
    assert oct((paths.per_host_dir / "modal_ssh_key.pub").stat().st_mode & 0o777) == oct(0o644)
    assert (paths.per_host_dir / "known_hosts").is_symlink()
    assert (paths.per_host_dir / "known_hosts").resolve() == paths.pin_store_by_name["known_hosts"].resolve()
    record = load_host_key_record(paths.pin_store_by_name["known_hosts"], host_id)
    assert record is not None and [pin.public_key for pin in record.pins] == ["ssh-ed25519 AAAA-sandbox"]
    assert not is_host_access_material_missing_locally(paths, material)
    # A second application changes nothing.
    assert materialize_host_access_material(paths, material) is False
    # The material round-trips through the collector.
    assert collect_host_access_material(paths) == material


def test_materialize_replaces_a_bootstrap_pin_with_the_records_user_pin(tmp_path: Path) -> None:
    instance = f"gcp_{uuid4().hex}"
    host_id = HostId.generate()
    paths = host_access_paths(tmp_path, instance, host_id)
    assert paths is not None
    store = paths.pin_store_by_name["vps_known_hosts"]
    pin_host_key(store, "10.1.1.1", 22, "ssh-ed25519 AAAA-bootstrap", host_id, HostKeyOrigin.BOOTSTRAP)
    material = HostAccessMaterial(
        layout="vps", files={}, pins={"vps_known_hosts": "[10.1.1.1]:22 ssh-ed25519 AAAA-rotated\n"}
    )
    assert is_host_access_material_missing_locally(paths, material)

    assert materialize_host_access_material(paths, material) is True

    record = load_host_key_record(store, host_id)
    assert record is not None and [pin.public_key for pin in record.pins] == ["ssh-ed25519 AAAA-rotated"]


def test_derive_openssh_public_key_line_roundtrips_an_openssh_format_key() -> None:
    private_key = ed25519.Ed25519PrivateKey.generate()
    private_text = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    expected_public = (
        private_key.public_key()
        .public_bytes(encoding=serialization.Encoding.OpenSSH, format=serialization.PublicFormat.OpenSSH)
        .decode("utf-8")
    )

    assert derive_openssh_public_key_line(private_text) == expected_public


def test_derive_openssh_public_key_line_roundtrips_mngrs_traditional_pem_rsa_key() -> None:
    # The legacy flavor older mngr installs wrote for client keys (mngr now
    # generates Ed25519): RSA in traditional PEM ("-----BEGIN RSA PRIVATE
    # KEY-----"), which needs the PEM loader, not the OpenSSH one. Records
    # synced from those installs still carry these keys.
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_text = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    expected_public = (
        private_key.public_key()
        .public_bytes(encoding=serialization.Encoding.OpenSSH, format=serialization.PublicFormat.OpenSSH)
        .decode("utf-8")
    )

    assert private_text.startswith("-----BEGIN RSA PRIVATE KEY-----")
    assert derive_openssh_public_key_line(private_text) == expected_public


def test_derive_openssh_public_key_line_returns_none_for_garbage() -> None:
    assert derive_openssh_public_key_line("not a key at all") is None


_MACHINE_KEY_AT_THE_BAKE = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBakeTimeMachineKey5518"
_MACHINE_KEY_AFTER_ADOPTION = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIRotatedMachineKey5518"
_CONTAINER_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIContainerKey5518"


@pytest.mark.parametrize(
    ("public_key", "expected"),
    [
        ("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKey", "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKey"),
        ("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKey root@machine\n", "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKey"),
        ("ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAAB", None),
        ("ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTY", None),
        ("ssh-ed25519", None),
        ("", None),
    ],
)
def test_only_an_ed25519_key_is_given_as_a_line_and_without_its_comment(public_key: str, expected: str | None) -> None:
    assert ed25519_public_key_line(public_key) == expected


@pytest.mark.parametrize(
    ("instance", "key_file_name"),
    [("docker", "docker_ssh_key"), ("lima", "root_ssh_key"), (f"modal_{'4' * 32}", "modal_ssh_key")],
)
def test_a_hosts_own_client_key_is_read_as_its_public_half(tmp_path: Path, instance: str, key_file_name: str) -> None:
    paths = host_access_paths(tmp_path, instance, HostId.generate())
    assert paths is not None
    paths.per_host_dir.mkdir(parents=True)
    private_key_text = generate_test_ssh_private_key()
    (paths.per_host_dir / key_file_name).write_text(private_key_text)

    public_key = read_per_host_client_public_key(paths)

    assert public_key == derive_openssh_public_key_line(private_key_text)
    assert public_key is not None and public_key.startswith("ssh-ed25519 ") and len(public_key.split()) == 2


def test_a_host_reached_with_its_providers_shared_key_has_no_client_key_of_its_own(tmp_path: Path) -> None:
    """mngr_lima links a healed legacy host's key slot to the provider-wide key, which is no key of one host's owner."""
    linked_paths = host_access_paths(tmp_path, "lima", HostId.generate())
    keyless_paths = host_access_paths(tmp_path, "docker", HostId.generate())
    assert linked_paths is not None and keyless_paths is not None
    keys_dir = linked_paths.per_host_dir.parent.parent
    linked_paths.per_host_dir.mkdir(parents=True)
    (keys_dir / "root_ssh_key").write_text(generate_test_ssh_private_key())
    (linked_paths.per_host_dir / "root_ssh_key").symlink_to(Path("..") / ".." / "root_ssh_key")

    assert read_per_host_client_public_key(linked_paths) is None
    assert read_per_host_client_public_key(keyless_paths) is None


def test_a_client_key_that_is_not_ed25519_is_not_read(tmp_path: Path) -> None:
    paths = host_access_paths(tmp_path, "docker", HostId.generate())
    assert paths is not None
    paths.per_host_dir.mkdir(parents=True)
    rsa_private_text = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
        .decode("utf-8")
    )
    (paths.per_host_dir / "docker_ssh_key").write_text(rsa_private_text)

    assert read_per_host_client_public_key(paths) is None


def test_an_imbue_cloud_machines_host_key_is_the_pin_at_its_own_sshd_before_and_after_adoption(tmp_path: Path) -> None:
    """The store pins the machine and its container at two ports of one address; only the first is the machine's."""
    host_id = HostId.generate()
    paths = host_access_paths(tmp_path, f"imbue_cloud_{uuid4()}", host_id)
    assert paths is not None
    paths.per_host_dir.mkdir(parents=True)
    store = paths.pin_store_by_name["known_hosts"]
    record_bound_endpoints(
        paths.per_host_dir, BoundEndpoints(vps_address="203.0.113.7", ssh_port=22041, container_ssh_port=22042)
    )
    pin_host_key(store, "203.0.113.7", 22042, _CONTAINER_KEY, host_id, HostKeyOrigin.BOOTSTRAP)
    pin_host_key(
        store, "203.0.113.7", 22041, f"{_MACHINE_KEY_AT_THE_BAKE} root@slice", host_id, HostKeyOrigin.BOOTSTRAP
    )

    key_before_adoption = read_pinned_machine_host_key(paths)
    pin_host_key(store, "203.0.113.7", 22041, _MACHINE_KEY_AFTER_ADOPTION, host_id, HostKeyOrigin.USER)
    key_after_adoption = read_pinned_machine_host_key(paths)

    assert key_before_adoption == _MACHINE_KEY_AT_THE_BAKE
    assert key_after_adoption == _MACHINE_KEY_AFTER_ADOPTION


def test_an_imbue_cloud_machine_whose_endpoint_is_not_on_record_or_holds_no_ed25519_pin_has_no_host_key(
    tmp_path: Path,
) -> None:
    host_id, other_host_id = HostId.generate(), HostId.generate()
    instance = f"imbue_cloud_{uuid4()}"
    unrecorded_paths = host_access_paths(tmp_path, instance, host_id)
    rsa_paths = host_access_paths(tmp_path, instance, other_host_id)
    assert unrecorded_paths is not None and rsa_paths is not None
    for paths in (unrecorded_paths, rsa_paths):
        paths.per_host_dir.mkdir(parents=True)
    pin_host_key(
        unrecorded_paths.pin_store_by_name["known_hosts"],
        "203.0.113.7",
        22041,
        _MACHINE_KEY_AT_THE_BAKE,
        host_id,
        HostKeyOrigin.BOOTSTRAP,
    )
    record_bound_endpoints(
        rsa_paths.per_host_dir, BoundEndpoints(vps_address="203.0.113.8", ssh_port=22051, container_ssh_port=22052)
    )
    pin_host_key(
        rsa_paths.pin_store_by_name["known_hosts"],
        "203.0.113.8",
        22051,
        "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAAB",
        other_host_id,
        HostKeyOrigin.BOOTSTRAP,
    )
    pin_host_key(
        rsa_paths.pin_store_by_name["known_hosts"],
        "203.0.113.8",
        22052,
        _CONTAINER_KEY,
        other_host_id,
        HostKeyOrigin.USER,
    )

    assert read_pinned_machine_host_key(unrecorded_paths) is None
    assert read_pinned_machine_host_key(rsa_paths) is None


def test_a_vps_machines_host_key_is_this_hosts_pin_in_the_vps_store(tmp_path: Path) -> None:
    instance = f"aws_{uuid4().hex}"
    host_id, other_host_id = HostId.generate(), HostId.generate()
    paths = host_access_paths(tmp_path, instance, host_id)
    assert paths is not None
    paths.per_host_dir.mkdir(parents=True)
    (paths.per_host_dir / "host_key.pub").write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMadeAtCreate5518 mngr\n")
    vps_store = paths.pin_store_by_name["vps_known_hosts"]
    pin_host_key(
        vps_store, "10.0.0.9", 22, "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOtherHost", other_host_id, HostKeyOrigin.USER
    )
    pin_host_key(
        paths.pin_store_by_name["container_known_hosts"], "10.0.0.5", 2222, _CONTAINER_KEY, host_id, HostKeyOrigin.USER
    )

    key_before_a_pin = read_pinned_machine_host_key(paths)
    pin_host_key(vps_store, "10.0.0.5", 22, f"{_MACHINE_KEY_AFTER_ADOPTION} root@vps", host_id, HostKeyOrigin.USER)
    key_once_pinned = read_pinned_machine_host_key(paths)

    assert key_before_a_pin == "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMadeAtCreate5518"
    assert key_once_pinned == _MACHINE_KEY_AFTER_ADOPTION


def test_a_vps_this_device_holds_nothing_for_has_no_host_key(tmp_path: Path) -> None:
    paths = host_access_paths(tmp_path, f"gcp_{uuid4().hex}", HostId.generate())
    assert paths is not None

    assert read_pinned_machine_host_key(paths) is None
    assert not paths.per_host_dir.parent.parent.exists()


@pytest.mark.parametrize("instance", ["docker", "lima", f"modal_{'5' * 32}"])
def test_a_host_with_no_machine_of_its_own_has_no_machine_host_key(tmp_path: Path, instance: str) -> None:
    host_id = HostId.generate()
    paths = host_access_paths(tmp_path, instance, host_id)
    assert paths is not None
    paths.per_host_dir.mkdir(parents=True)
    for store in paths.pin_store_by_name.values():
        pin_host_key(store, "127.0.0.1", 2222, _CONTAINER_KEY, host_id, HostKeyOrigin.USER)

    assert read_pinned_machine_host_key(paths) is None
