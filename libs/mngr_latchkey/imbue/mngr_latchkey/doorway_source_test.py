import re
from pathlib import Path

import pytest
from pydantic import Field
from pydantic import ValidationError

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.mngr_latchkey.doorway_source import DoorwayVersion
from imbue.mngr_latchkey.doorway_source import InvalidDoorwayVersionError
from imbue.mngr_latchkey.doorway_source import TEMPLATE_DOORWAY_CONFIG_RELATIVE_PATH
from imbue.mngr_latchkey.doorway_source import TemplateDoorwayConfigError
from imbue.mngr_latchkey.doorway_source import parse_template_doorway_version
from imbue.mngr_latchkey.doorway_source import read_template_doorway_version_file
from imbue.mngr_latchkey.testing import TEMPLATE_DOORWAY_CONFIGS_NAMING_A_RELEASE
from imbue.mngr_latchkey.testing import TEMPLATE_DOORWAY_CONFIGS_NAMING_NO_VERSION
from imbue.mngr_latchkey.testing import TEMPLATE_DOORWAY_CONFIGS_REFUSED


class _NamesADoorway(FrozenModel):
    """A model with one field of the version's type, for the type's validation under pydantic."""

    version: DoorwayVersion = Field(description="The release named.")


@pytest.mark.parametrize("version", ["0.1.0", "0.3.0", "12.0.7", "0.0.0"])
def test_a_release_of_the_doorway_is_three_numbers(version: str) -> None:
    assert DoorwayVersion(version) == version
    assert _NamesADoorway.model_validate({"version": version}).version == DoorwayVersion(version)


@pytest.mark.parametrize("version", ["0.3", "v0.3.0", "0.03.0", "0.3.0~dev.20261129.abcdef", "", " 0.3.0", "0.3.0\n"])
def test_what_is_not_three_numbers_names_no_release_of_the_doorway(version: str) -> None:
    with pytest.raises(InvalidDoorwayVersionError, match=r"not a release of the doorway \(X\.Y\.Z\)"):
        DoorwayVersion(version)
    with pytest.raises(ValidationError):
        _NamesADoorway.model_validate({"version": version})


@pytest.mark.parametrize("config_text", TEMPLATE_DOORWAY_CONFIGS_NAMING_NO_VERSION)
def test_a_doorway_file_whose_version_is_absent_or_commented_out_names_none(config_text: str) -> None:
    assert parse_template_doorway_version(config_text, "doorway.toml") is None


@pytest.mark.parametrize(("config_text", "expected_version"), TEMPLATE_DOORWAY_CONFIGS_NAMING_A_RELEASE)
def test_a_doorway_file_naming_a_release_is_read(config_text: str, expected_version: str) -> None:
    assert parse_template_doorway_version(config_text, "doorway.toml") == DoorwayVersion(expected_version)


@pytest.mark.parametrize("config_text", TEMPLATE_DOORWAY_CONFIGS_REFUSED)
def test_a_doorway_file_naming_what_is_not_a_release_is_refused_with_its_source_and_its_text(
    config_text: str,
) -> None:
    with pytest.raises(TemplateDoorwayConfigError, match="the-tag/system/config/doorway.toml") as refusal:
        parse_template_doorway_version(config_text, "the-tag/system/config/doorway.toml")

    # The TOML that could not be parsed is quoted by the parser; a value that is not a release by this reader.
    assert "not valid TOML" in str(refusal.value) or repr(config_text) in str(refusal.value)


def test_a_template_tree_without_the_doorway_file_names_none(tmp_path: Path) -> None:
    assert read_template_doorway_version_file(tmp_path / TEMPLATE_DOORWAY_CONFIG_RELATIVE_PATH) is None


@pytest.mark.parametrize(("config_text", "expected_version"), TEMPLATE_DOORWAY_CONFIGS_NAMING_A_RELEASE)
def test_a_template_trees_doorway_file_is_read_where_the_template_keeps_it(
    tmp_path: Path, config_text: str, expected_version: str
) -> None:
    config_path = tmp_path / TEMPLATE_DOORWAY_CONFIG_RELATIVE_PATH
    config_path.parent.mkdir(parents=True)
    config_path.write_text(config_text)

    assert read_template_doorway_version_file(config_path) == DoorwayVersion(expected_version)


@pytest.mark.parametrize("config_text", TEMPLATE_DOORWAY_CONFIGS_NAMING_NO_VERSION)
def test_a_template_trees_doorway_file_that_names_no_version_names_none(tmp_path: Path, config_text: str) -> None:
    config_path = tmp_path / TEMPLATE_DOORWAY_CONFIG_RELATIVE_PATH
    config_path.parent.mkdir(parents=True)
    config_path.write_text(config_text)

    assert read_template_doorway_version_file(config_path) is None


@pytest.mark.parametrize("config_text", TEMPLATE_DOORWAY_CONFIGS_REFUSED)
def test_a_template_trees_malformed_doorway_file_is_refused_naming_the_file(tmp_path: Path, config_text: str) -> None:
    config_path = tmp_path / TEMPLATE_DOORWAY_CONFIG_RELATIVE_PATH
    config_path.parent.mkdir(parents=True)
    config_path.write_text(config_text)

    with pytest.raises(TemplateDoorwayConfigError, match=re.escape(str(config_path))):
        read_template_doorway_version_file(config_path)


def test_a_template_trees_doorway_file_that_is_not_text_is_refused_naming_the_file(tmp_path: Path) -> None:
    config_path = tmp_path / TEMPLATE_DOORWAY_CONFIG_RELATIVE_PATH
    config_path.parent.mkdir(parents=True)
    config_path.write_bytes(b"version = \xff\xfe")

    with pytest.raises(TemplateDoorwayConfigError, match=f"Cannot read {re.escape(str(config_path))}"):
        read_template_doorway_version_file(config_path)
