import json
from pathlib import Path

import pytest

from imbue.mngr_latchkey.remote.doorway_package import DOORWAY_PACKAGE_MANIFEST_FILENAME
from imbue.mngr_latchkey.remote.doorway_package import load_doorway_machine_package
from imbue.mngr_latchkey.remote.errors import DoorwayPackageError
from imbue.mngr_latchkey.remote.mock_outer_host_test import DOORWAY_TEST_BOOTSTRAP_FILENAME
from imbue.mngr_latchkey.remote.mock_outer_host_test import DOORWAY_TEST_BOOTSTRAP_SCRIPT
from imbue.mngr_latchkey.remote.mock_outer_host_test import DOORWAY_TEST_PACKAGE_CONTENT
from imbue.mngr_latchkey.remote.mock_outer_host_test import DOORWAY_TEST_PACKAGE_FILENAME
from imbue.mngr_latchkey.remote.mock_outer_host_test import DOORWAY_TEST_PACKAGE_VERSION
from imbue.mngr_latchkey.remote.mock_outer_host_test import DOORWAY_TEST_PLUGIN_SKIPPED_MESSAGE_PREFIX
from imbue.mngr_latchkey.remote.mock_outer_host_test import write_doorway_package_directory


def test_the_package_is_read_from_the_directory_its_build_wrote(tmp_path: Path) -> None:
    directory = write_doorway_package_directory(tmp_path / "dist-package")

    package = load_doorway_machine_package(directory)

    assert package.package_version == DOORWAY_TEST_PACKAGE_VERSION
    assert package.package_filename == DOORWAY_TEST_PACKAGE_FILENAME
    assert package.package_path.read_bytes() == DOORWAY_TEST_PACKAGE_CONTENT
    assert package.bootstrap_script == DOORWAY_TEST_BOOTSTRAP_SCRIPT
    assert package.plugin_skipped_message_prefix == DOORWAY_TEST_PLUGIN_SKIPPED_MESSAGE_PREFIX


def test_a_manifest_of_a_newer_build_may_say_more(tmp_path: Path) -> None:
    directory = write_doorway_package_directory(tmp_path / "dist-package", release_channel="alpha")

    assert load_doorway_machine_package(directory).package_filename == DOORWAY_TEST_PACKAGE_FILENAME


def test_a_directory_without_a_manifest_is_refused(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()

    with pytest.raises(DoorwayPackageError, match="Cannot read the doorway package's manifest"):
        load_doorway_machine_package(tmp_path / "empty")


@pytest.mark.parametrize("manifest_text", ["{ not json", "[]", json.dumps({"package_name": "imbue-doorway"})])
def test_a_manifest_that_cannot_be_used_is_refused(tmp_path: Path, manifest_text: str) -> None:
    directory = tmp_path / "dist-package"
    directory.mkdir()
    (directory / DOORWAY_PACKAGE_MANIFEST_FILENAME).write_text(manifest_text)

    with pytest.raises(DoorwayPackageError, match="cannot be used"):
        load_doorway_machine_package(directory)


def test_a_package_of_another_generation_is_refused(tmp_path: Path) -> None:
    directory = write_doorway_package_directory(tmp_path / "dist-package", machine_generation=3)

    with pytest.raises(DoorwayPackageError, match="is of generation 3"):
        load_doorway_machine_package(directory)


@pytest.mark.parametrize("field", ["package_filename", "bootstrap_filename"])
def test_a_manifest_that_names_a_path_is_refused(tmp_path: Path, field: str) -> None:
    """Nothing the manifest says can point outside its own directory."""
    directory = write_doorway_package_directory(tmp_path / "dist-package", **{field: "../elsewhere/file"})

    with pytest.raises(DoorwayPackageError, match="names a path"):
        load_doorway_machine_package(directory)


def test_a_manifest_whose_package_is_missing_is_refused(tmp_path: Path) -> None:
    directory = write_doorway_package_directory(tmp_path / "dist-package")
    (directory / DOORWAY_TEST_PACKAGE_FILENAME).unlink()

    with pytest.raises(DoorwayPackageError, match="is missing"):
        load_doorway_machine_package(directory)


def test_a_manifest_whose_script_is_missing_is_refused(tmp_path: Path) -> None:
    directory = write_doorway_package_directory(tmp_path / "dist-package")
    (directory / DOORWAY_TEST_BOOTSTRAP_FILENAME).unlink()

    with pytest.raises(DoorwayPackageError, match="Cannot read the doorway package's bootstrap script"):
        load_doorway_machine_package(directory)
