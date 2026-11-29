"""The doorway's package for a machine, as this plugin is handed it.

A machine of generation 2 runs the doorway (``libs/doorway``), which this
plugin neither builds nor looks inside. Whatever ships the doorway hands this
plugin a directory holding three files the doorway's own build wrote: the
Debian package, the script that installs it, and a manifest naming both. A
provisioning pass uploads the first and runs the second, and so does whatever
installs the doorway on a machine it has just created
(:mod:`imbue.mngr_latchkey.remote.provisioning`).

CLEANUP: this module goes with the provisioning pass, once a machine's doorway
arrives baked into its image or installs its own releases (phases 9 and 10 of
specs/web-desktop-consolidation).
"""

from pathlib import Path
from typing import Final

from pydantic import ConfigDict
from pydantic import Field
from pydantic import ValidationError

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.mngr_latchkey.remote._machine import DOORWAY_MACHINE_GENERATION
from imbue.mngr_latchkey.remote._machine import MACHINE_GENERATION_FILE
from imbue.mngr_latchkey.remote._machine import machine_generation_write_command
from imbue.mngr_latchkey.remote.errors import DoorwayPackageError

DOORWAY_PACKAGE_MANIFEST_FILENAME: Final[str] = "manifest.json"


@pure
def doorway_machine_marking_command() -> str:
    """The POSIX ``sh`` command that marks a machine as one that is to run the doorway.

    For whatever creates a machine to run on it, as root, before any desktop's
    provisioning pass reaches it: the pass then installs the doorway's package
    and never the ``mngr-latchkey`` one.
    """
    return machine_generation_write_command(MACHINE_GENERATION_FILE, DOORWAY_MACHINE_GENERATION)


class _DoorwayPackageManifest(FrozenModel):
    """What the doorway's build says of the package it wrote. A newer build may say more."""

    model_config = ConfigDict(extra="ignore")

    package_name: str = Field(description="The name of the Debian package.")
    package_version: str = Field(description="The version of the Debian package.")
    package_filename: str = Field(description="The package's file, beside the manifest.")
    bootstrap_filename: str = Field(description="The script that installs the package, beside the manifest.")
    machine_generation: int = Field(description="The generation of machine software the package is.")
    plugin_skipped_message_prefix: str = Field(
        description="How the package's install starts a line of stderr that reports a plugin it skipped."
    )


class DoorwayMachinePackage(FrozenModel):
    """The doorway's package, ready to be installed on a machine."""

    package_version: str = Field(description="The version of the Debian package.")
    package_filename: str = Field(description="The name the package is uploaded under.")
    package_path: Path = Field(description="Where the package is on this computer.")
    bootstrap_script: str = Field(
        description=(
            "The POSIX sh script that installs the package and what it depends on. It reads the path the "
            "package was uploaded to from the shell variable _dw_deb."
        )
    )
    plugin_skipped_message_prefix: str = Field(
        description="How the install starts a line of stderr that reports a latchkey plugin it skipped."
    )


def load_doorway_machine_package(directory: Path) -> DoorwayMachinePackage:
    """Read the doorway's package from the directory its build wrote it to.

    Raises:
        DoorwayPackageError: when the manifest, the package or the script is
            missing or unreadable, or the package is of a generation other
            than the doorway's.
    """
    manifest_path = directory / DOORWAY_PACKAGE_MANIFEST_FILENAME
    try:
        manifest_text = manifest_path.read_text()
    except OSError as e:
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
    # Both names are plain file names: nothing the manifest says can point outside its directory.
    for filename in (manifest.package_filename, manifest.bootstrap_filename):
        if Path(filename).name != filename:
            raise DoorwayPackageError(f"The doorway package's manifest at {manifest_path} names a path: {filename}")
    package_path = directory / manifest.package_filename
    if not package_path.is_file():
        raise DoorwayPackageError(f"The doorway package {package_path} named by its manifest is missing")
    bootstrap_path = directory / manifest.bootstrap_filename
    try:
        bootstrap_script = bootstrap_path.read_text()
    except OSError as e:
        raise DoorwayPackageError(
            f"Cannot read the doorway package's bootstrap script at {bootstrap_path}: {e}"
        ) from e
    return DoorwayMachinePackage(
        package_version=manifest.package_version,
        package_filename=manifest.package_filename,
        package_path=package_path,
        bootstrap_script=bootstrap_script,
        plugin_skipped_message_prefix=manifest.plugin_skipped_message_prefix,
    )
