"""What installs the doorway on a machine, as this plugin is handed it.

A machine of generation 2 runs the doorway (``libs/doorway``), which this
plugin neither builds nor looks inside. Whatever ships the doorway hands this
plugin a directory the doorway's own build wrote: a manifest, the installer the
manifest names, and the Debian packages it names, one for each architecture
the build was asked for. A build that was asked for none holds none, and the
installer then takes the doorway from Imbue's apt repository. A provisioning
pass runs the installer, and so does whatever installs the doorway on a
machine it has just created
(:mod:`imbue.mngr_latchkey.remote.provisioning`).
"""

from pathlib import Path
from typing import Final
from typing import assert_never

from pydantic import ConfigDict
from pydantic import Field
from pydantic import ValidationError

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.mngr_latchkey.doorway_source import DoorwayRepository
from imbue.mngr_latchkey.doorway_source import DoorwaySource
from imbue.mngr_latchkey.primitives import DebianArchitecture
from imbue.mngr_latchkey.remote._machine import DOORWAY_MACHINE_GENERATION
from imbue.mngr_latchkey.remote._machine import MACHINE_GENERATION_FILE
from imbue.mngr_latchkey.remote._machine import machine_generation_write_command
from imbue.mngr_latchkey.remote.errors import DoorwayPackageError

DOORWAY_PACKAGE_MANIFEST_FILENAME: Final[str] = "manifest.json"


@pure
def doorway_machine_marking_command() -> str:
    """The POSIX ``sh`` command that marks a machine as one that is to run the doorway.

    For whatever creates a machine to run on it, as root, before any desktop's
    provisioning pass reaches it: the pass then installs the doorway and never
    the ``mngr-latchkey`` package.
    """
    return machine_generation_write_command(MACHINE_GENERATION_FILE, DOORWAY_MACHINE_GENERATION)


class _ManifestLocalPackage(FrozenModel):
    """What the doorway's build says of one package it wrote beside its manifest."""

    model_config = ConfigDict(extra="ignore")

    filename: str = Field(description="The package's file, beside the manifest.")
    version: str = Field(description="The version of the Debian package.")


class _DoorwayPackageManifest(FrozenModel):
    """What the doorway's build says of what it wrote. A newer build may say more."""

    model_config = ConfigDict(extra="ignore")

    installer_filename: str = Field(description="The script that installs the doorway, beside the manifest.")
    machine_generation: int = Field(description="The generation of machine software the doorway is.")
    local_packages: dict[DebianArchitecture, _ManifestLocalPackage] = Field(
        description="The packages the build wrote, by the Debian architecture each is for; empty when it wrote none."
    )


class DoorwayLocalPackage(FrozenModel):
    """A build of the doorway's package that this computer holds, for machines of one architecture."""

    version: str = Field(description="The version of the Debian package.")
    filename: str = Field(description="The name the package is uploaded under.")
    path: Path = Field(description="Where the package is on this computer.")


class DoorwayMachinePackage(FrozenModel):
    """What installs the doorway on a machine: its installer, and the packages this computer holds for it to install."""

    installer_script: str = Field(
        description=(
            "The POSIX sh script that installs the doorway, sent as the text of one remote command after lines "
            "that set the shell variables it reads: _dw_repository, _dw_channel, _dw_local_package, "
            "_dw_local_package_version and _dw_version."
        )
    )
    local_package_by_architecture: dict[DebianArchitecture, DoorwayLocalPackage] = Field(
        description=(
            "The packages this computer holds, by the Debian architecture each is for. Empty for a build that "
            "holds none, whose installer takes the doorway from Imbue's apt repository."
        )
    )


@pure
def describe_local_packages(package: DoorwayMachinePackage) -> str:
    """The packages ``package`` holds as ``"<architecture> <version>, ..."``, by architecture; empty when it holds none."""
    return ", ".join(
        f"{architecture} {local_package.version}"
        for architecture, local_package in sorted(package.local_package_by_architecture.items())
    )


@pure
def doorway_package_for_source(package: DoorwayMachinePackage, source: DoorwaySource) -> DoorwayMachinePackage:
    """``package`` as the machines of an env that follows ``source`` are given it.

    A machine of an env that follows the release repository runs a released
    doorway and nothing else, so it is given the installer alone, whatever
    packages this computer holds: a package here is a development build of a
    checkout's doorway. An env that follows the dev repository takes the
    package, which is how a change to the doorway reaches its machines.
    """
    match source.repository:
        case DoorwayRepository.RELEASE:
            return DoorwayMachinePackage(installer_script=package.installer_script, local_package_by_architecture={})
        case DoorwayRepository.DEV:
            return package
        case _ as unreachable:
            assert_never(unreachable)


def load_doorway_machine_package(directory: Path) -> DoorwayMachinePackage:
    """Read what installs the doorway from the directory the doorway's build wrote it to.

    Raises:
        DoorwayPackageError: when the manifest, the installer or a package the
            manifest names is missing or unreadable, the manifest names a
            path, or what it describes is of a generation other than the
            doorway's.
    """
    manifest_path = directory / DOORWAY_PACKAGE_MANIFEST_FILENAME
    try:
        manifest_text = manifest_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise DoorwayPackageError(f"Cannot read the doorway package's manifest at {manifest_path}: {e}") from e
    try:
        manifest = _DoorwayPackageManifest.model_validate_json(manifest_text)
    except ValidationError as e:
        raise DoorwayPackageError(f"The doorway package's manifest at {manifest_path} cannot be used: {e}") from e
    if manifest.machine_generation != DOORWAY_MACHINE_GENERATION:
        raise DoorwayPackageError(
            f"The package at {directory} is of generation {manifest.machine_generation}, and the doorway this "
            f"build drives is generation {DOORWAY_MACHINE_GENERATION}"
        )
    # Every name is a plain file name: nothing the manifest says can point outside its directory.
    named_filenames = (manifest.installer_filename, *(entry.filename for entry in manifest.local_packages.values()))
    for filename in named_filenames:
        if Path(filename).name != filename:
            raise DoorwayPackageError(f"The doorway package's manifest at {manifest_path} names a path: {filename}")
        if "\0" in filename:
            raise DoorwayPackageError(
                f"The doorway package's manifest at {manifest_path} names a file no directory can hold: {filename!r}"
            )
    installer_path = directory / manifest.installer_filename
    try:
        installer_script = installer_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise DoorwayPackageError(f"Cannot read the doorway's installer at {installer_path}: {e}") from e
    local_package_by_architecture = {
        architecture: DoorwayLocalPackage(
            version=entry.version, filename=entry.filename, path=directory / entry.filename
        )
        for architecture, entry in manifest.local_packages.items()
    }
    for local_package in local_package_by_architecture.values():
        if not local_package.path.is_file():
            raise DoorwayPackageError(f"The doorway package {local_package.path} named by its manifest is missing")
    return DoorwayMachinePackage(
        installer_script=installer_script, local_package_by_architecture=local_package_by_architecture
    )
