import json
from pathlib import Path

import pytest

from imbue.mngr_latchkey.doorway_source import DoorwayChannel
from imbue.mngr_latchkey.doorway_source import DoorwayRepository
from imbue.mngr_latchkey.doorway_source import DoorwaySource
from imbue.mngr_latchkey.primitives import DebianArchitecture
from imbue.mngr_latchkey.remote.doorway_package import DOORWAY_PACKAGE_MANIFEST_FILENAME
from imbue.mngr_latchkey.remote.doorway_package import doorway_package_for_source
from imbue.mngr_latchkey.remote.doorway_package import load_doorway_machine_package
from imbue.mngr_latchkey.remote.errors import DoorwayPackageError
from imbue.mngr_latchkey.remote.mock_outer_host_test import DOORWAY_TEST_INSTALLER_FILENAME
from imbue.mngr_latchkey.remote.mock_outer_host_test import DOORWAY_TEST_INSTALLER_SCRIPT
from imbue.mngr_latchkey.remote.mock_outer_host_test import DOORWAY_TEST_PACKAGE_CONTENT
from imbue.mngr_latchkey.remote.mock_outer_host_test import DOORWAY_TEST_PACKAGE_VERSION
from imbue.mngr_latchkey.remote.mock_outer_host_test import doorway_test_package_filename
from imbue.mngr_latchkey.remote.mock_outer_host_test import write_doorway_package_directory


def test_the_installer_and_each_package_are_read_from_the_directory_the_build_wrote(tmp_path: Path) -> None:
    directory = write_doorway_package_directory(tmp_path / "dist-package", package_architectures=("amd64", "arm64"))

    package = load_doorway_machine_package(directory)

    assert package.installer_script == DOORWAY_TEST_INSTALLER_SCRIPT
    assert sorted(package.local_package_by_architecture) == ["amd64", "arm64"]
    for architecture in ("amd64", "arm64"):
        local_package = package.local_package_by_architecture[DebianArchitecture(architecture)]
        assert local_package.version == DOORWAY_TEST_PACKAGE_VERSION
        assert local_package.filename == doorway_test_package_filename(architecture)
        assert local_package.path == directory / doorway_test_package_filename(architecture)
        assert local_package.path.read_bytes() == DOORWAY_TEST_PACKAGE_CONTENT


def test_what_a_packaged_app_ships_holds_the_installer_and_no_package(tmp_path: Path) -> None:
    directory = write_doorway_package_directory(tmp_path / "machine-package", package_architectures=())

    package = load_doorway_machine_package(directory)

    assert package.installer_script == DOORWAY_TEST_INSTALLER_SCRIPT
    assert package.local_package_by_architecture == {}


@pytest.mark.parametrize("channel", list(DoorwayChannel))
def test_a_machine_that_follows_the_release_repository_is_given_the_installer_and_no_package(
    tmp_path: Path, channel: DoorwayChannel
) -> None:
    """A package a checkout holds is a development build, which no machine of a release tier is to run."""
    held = load_doorway_machine_package(
        write_doorway_package_directory(tmp_path / "dist-package", package_architectures=("amd64", "arm64"))
    )

    given = doorway_package_for_source(held, DoorwaySource(repository=DoorwayRepository.RELEASE, channel=channel))

    assert given.installer_script == DOORWAY_TEST_INSTALLER_SCRIPT
    assert given.local_package_by_architecture == {}
    # What the directory held is left as it was read, for whoever else is given it.
    assert sorted(held.local_package_by_architecture) == ["amd64", "arm64"]


def test_a_machine_that_follows_the_dev_repository_is_given_the_packages_the_directory_holds(tmp_path: Path) -> None:
    held = load_doorway_machine_package(
        write_doorway_package_directory(tmp_path / "dist-package", package_architectures=("amd64",))
    )

    given = doorway_package_for_source(
        held, DoorwaySource(repository=DoorwayRepository.DEV, channel=DoorwayChannel.ALPHA)
    )

    assert given == held


def test_an_installer_with_no_package_is_given_as_it_is_whatever_the_repository(tmp_path: Path) -> None:
    held = load_doorway_machine_package(
        write_doorway_package_directory(tmp_path / "machine-package", package_architectures=())
    )

    for repository in DoorwayRepository:
        source = DoorwaySource(repository=repository, channel=DoorwayChannel.STABLE)
        assert doorway_package_for_source(held, source) == held


def test_a_manifest_of_a_newer_build_may_say_more(tmp_path: Path) -> None:
    directory = write_doorway_package_directory(
        tmp_path / "dist-package",
        release_channel="alpha",
        local_packages={
            "amd64": {
                "filename": doorway_test_package_filename("amd64"),
                "version": DOORWAY_TEST_PACKAGE_VERSION,
                "sha256": "a digest this build does not read",
            }
        },
    )

    package = load_doorway_machine_package(directory)

    assert package.local_package_by_architecture[DebianArchitecture("amd64")].version == DOORWAY_TEST_PACKAGE_VERSION


def test_a_directory_without_a_manifest_is_refused(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()

    with pytest.raises(DoorwayPackageError, match="Cannot read the doorway package's manifest"):
        load_doorway_machine_package(tmp_path / "empty")


@pytest.mark.parametrize(
    "manifest_text",
    [
        "{ not json",
        "[]",
        json.dumps({"installer_filename": "install.sh"}),
        json.dumps({"installer_filename": "install.sh", "machine_generation": 2}),
        json.dumps({"installer_filename": "install.sh", "machine_generation": 2, "local_packages": {"amd64": {}}}),
        json.dumps(
            {
                "installer_filename": "install.sh",
                "machine_generation": 2,
                "local_packages": {"": {"filename": "imbue-doorway.deb", "version": "0.3.0"}},
            }
        ),
        # The manifest of the build before the doorway had an installer.
        json.dumps(
            {
                "package_name": "imbue-doorway",
                "package_version": "0.1.0+0123456789ab",
                "package_filename": "imbue-doorway_0.1.0+0123456789ab_all.deb",
                "bootstrap_filename": "bootstrap.sh",
                "machine_generation": 2,
                "plugin_skipped_message_prefix": "imbue-doorway: skipped latchkey plugin ",
            }
        ),
    ],
)
def test_a_manifest_that_cannot_be_used_is_refused(tmp_path: Path, manifest_text: str) -> None:
    directory = tmp_path / "dist-package"
    directory.mkdir()
    (directory / DOORWAY_PACKAGE_MANIFEST_FILENAME).write_text(manifest_text)

    with pytest.raises(DoorwayPackageError, match="cannot be used"):
        load_doorway_machine_package(directory)


def test_a_manifest_that_is_not_text_is_refused(tmp_path: Path) -> None:
    directory = tmp_path / "dist-package"
    directory.mkdir()
    (directory / DOORWAY_PACKAGE_MANIFEST_FILENAME).write_bytes(b"\xff\xfe not UTF-8")

    with pytest.raises(DoorwayPackageError, match="Cannot read the doorway package's manifest"):
        load_doorway_machine_package(directory)


def test_a_package_of_another_generation_is_refused(tmp_path: Path) -> None:
    directory = write_doorway_package_directory(tmp_path / "dist-package", machine_generation=3)

    with pytest.raises(DoorwayPackageError, match="is of generation 3"):
        load_doorway_machine_package(directory)


@pytest.mark.parametrize(
    "manifest_overrides",
    [
        {"installer_filename": "../elsewhere/install.sh"},
        {"installer_filename": "/etc/passwd"},
        {"local_packages": {"amd64": {"filename": "../elsewhere/imbue-doorway.deb", "version": "0.3.0"}}},
        {"local_packages": {"amd64": {"filename": "nested/imbue-doorway.deb", "version": "0.3.0"}}},
    ],
)
def test_a_manifest_that_names_a_path_is_refused(tmp_path: Path, manifest_overrides: dict[str, object]) -> None:
    """Nothing the manifest says can point outside its own directory."""
    directory = write_doorway_package_directory(
        tmp_path / "dist-package", package_architectures=("amd64",), **manifest_overrides
    )

    with pytest.raises(DoorwayPackageError, match="names a path"):
        load_doorway_machine_package(directory)


def test_a_manifest_whose_package_is_missing_is_refused(tmp_path: Path) -> None:
    directory = write_doorway_package_directory(tmp_path / "dist-package", package_architectures=("amd64", "arm64"))
    (directory / doorway_test_package_filename("arm64")).unlink()

    with pytest.raises(DoorwayPackageError, match=r"_arm64\.deb named by its manifest is missing"):
        load_doorway_machine_package(directory)


def test_a_manifest_whose_installer_is_missing_is_refused(tmp_path: Path) -> None:
    directory = write_doorway_package_directory(tmp_path / "dist-package")
    (directory / DOORWAY_TEST_INSTALLER_FILENAME).unlink()

    with pytest.raises(DoorwayPackageError, match="Cannot read the doorway's installer"):
        load_doorway_machine_package(directory)


def test_an_installer_that_is_not_text_is_refused(tmp_path: Path) -> None:
    directory = write_doorway_package_directory(tmp_path / "dist-package")
    (directory / DOORWAY_TEST_INSTALLER_FILENAME).write_bytes(b"\xff\xfe not UTF-8")

    with pytest.raises(DoorwayPackageError, match="Cannot read the doorway's installer"):
        load_doorway_machine_package(directory)


@pytest.mark.parametrize(
    "manifest_overrides",
    [
        {"installer_filename": "install\0.sh"},
        {"local_packages": {"amd64": {"filename": "imbue-doorway\0.deb", "version": "0.3.0"}}},
    ],
)
def test_a_manifest_that_names_a_file_no_directory_can_hold_is_refused(
    tmp_path: Path, manifest_overrides: dict[str, object]
) -> None:
    directory = write_doorway_package_directory(
        tmp_path / "dist-package", package_architectures=("amd64",), **manifest_overrides
    )

    with pytest.raises(DoorwayPackageError, match="names a file no directory can hold"):
        load_doorway_machine_package(directory)
