import re
import tomllib
from enum import auto
from pathlib import Path
from typing import Any
from typing import Final
from typing import Self

from pydantic import Field
from pydantic import GetCoreSchemaHandler
from pydantic_core import CoreSchema
from pydantic_core import core_schema

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.primitives import NonEmptyStr
from imbue.imbue_common.pure import pure

# A release of the doorway is ``X.Y.Z`` and nothing else, spelled as apt-mirror
# and the doorway's own build spell it: a machine is asked for the version as
# it is written, so ``0.03.0`` names no package even where ``0.3.0`` is one.
_DOORWAY_RELEASE_VERSION_PATTERN: Final[str] = r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
_DOORWAY_RELEASE_VERSION_RE: Final[re.Pattern[str]] = re.compile(_DOORWAY_RELEASE_VERSION_PATTERN)

# Where a template's tree names the doorway release its machines are to run,
# and the key of that file which names it.
TEMPLATE_DOORWAY_CONFIG_RELATIVE_PATH: Final[Path] = Path("system/config/doorway.toml")
_TEMPLATE_DOORWAY_VERSION_KEY: Final[str] = "version"


class InvalidDoorwayVersionError(ValueError):
    """Raised when a string that is to name a release of the doorway is not ``X.Y.Z``."""


class TemplateDoorwayConfigError(ValueError):
    """Raised when a template's ``doorway.toml`` cannot be read, or names a doorway version that is not a release."""


class DoorwayVersion(NonEmptyStr):
    """A release of the doorway, ``X.Y.Z``: what a template names, and what a machine is asked to install."""

    def __new__(cls, value: str) -> Self:
        if _DOORWAY_RELEASE_VERSION_RE.fullmatch(value) is None:
            raise InvalidDoorwayVersionError(f"{value!r} is not a release of the doorway (X.Y.Z)")
        return super().__new__(cls, value)

    @classmethod
    def __get_pydantic_core_schema__(
        cls,
        source_type: Any,
        handler: GetCoreSchemaHandler,
    ) -> CoreSchema:
        return core_schema.no_info_after_validator_function(
            cls,
            core_schema.str_schema(pattern=f"^{_DOORWAY_RELEASE_VERSION_PATTERN}$"),
            serialization=core_schema.to_string_ser_schema(),
        )


class DoorwayRepository(UpperCaseStrEnum):
    """One of Imbue's apt repositories for the doorway's package: its releases, or development builds."""

    RELEASE = auto()
    DEV = auto()


class DoorwayChannel(UpperCaseStrEnum):
    """A release channel of the doorway, which is a suite of the repository a machine follows."""

    STABLE = auto()
    BETA = auto()
    ALPHA = auto()


class DoorwaySource(FrozenModel):
    """Where a machine that is given no package takes the doorway from, and what it follows afterwards."""

    repository: DoorwayRepository = Field(description="The apt repository the machine follows.")
    channel: DoorwayChannel = Field(description="The suite of that repository the machine follows.")


DEFAULT_DOORWAY_SOURCE: Final[DoorwaySource] = DoorwaySource(
    repository=DoorwayRepository.RELEASE, channel=DoorwayChannel.STABLE
)


@pure
def doorway_repository_word(repository: DoorwayRepository) -> str:
    """The repository's lowercase name: what ``--doorway-repository`` takes, and what the doorway's installer reads."""
    return repository.value.lower()


@pure
def doorway_channel_word(channel: DoorwayChannel) -> str:
    """The channel's lowercase name: what ``--doorway-channel`` takes, and what the repository names its suite."""
    return channel.value.lower()


DOORWAY_REPOSITORY_WORDS: Final[tuple[str, ...]] = tuple(
    doorway_repository_word(repository) for repository in DoorwayRepository
)
DOORWAY_CHANNEL_WORDS: Final[tuple[str, ...]] = tuple(doorway_channel_word(channel) for channel in DoorwayChannel)


@pure
def doorway_repository_of_word(word: str) -> DoorwayRepository:
    """The repository a command-line word names, once the word was held to :data:`DOORWAY_REPOSITORY_WORDS`."""
    return DoorwayRepository(word.upper())


@pure
def doorway_channel_of_word(word: str) -> DoorwayChannel:
    """The channel a command-line word names, once the word was held to :data:`DOORWAY_CHANNEL_WORDS`."""
    return DoorwayChannel(word.upper())


@pure
def parse_template_doorway_version(
    config_text: str,
    # What the text was read from, for the error that refuses it.
    source: str,
) -> DoorwayVersion | None:
    """The doorway release a template's ``doorway.toml`` names, or None for a file that names none.

    A file whose ``version`` is commented out, or absent, names none. A value
    that is not a release, ``X.Y.Z``, is refused with the file's text: no
    suite of the doorway's repository could ever list it.

    Raises:
        TemplateDoorwayConfigError: when the text is not TOML, or names a
            version that is not a release.
    """
    try:
        config = tomllib.loads(config_text)
    except tomllib.TOMLDecodeError as e:
        raise TemplateDoorwayConfigError(f"{source} is not valid TOML: {e}") from e
    if _TEMPLATE_DOORWAY_VERSION_KEY not in config:
        return None
    version = config[_TEMPLATE_DOORWAY_VERSION_KEY]
    refusal = TemplateDoorwayConfigError(
        f"{source} names the doorway version {version!r}, which is not a release (X.Y.Z): {config_text!r}"
    )
    if not isinstance(version, str):
        raise refusal
    try:
        return DoorwayVersion(version)
    except InvalidDoorwayVersionError as e:
        raise refusal from e


def read_template_doorway_version_file(path: Path) -> DoorwayVersion | None:
    """The doorway release a template tree's ``doorway.toml`` at ``path`` names, or None for a tree that names none.

    A tree without the file names none, as one from before the doorway does.

    Raises:
        TemplateDoorwayConfigError: when the file is there and cannot be
            read, is not TOML, or names a version that is not a release.
    """
    if not path.is_file():
        return None
    try:
        config_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise TemplateDoorwayConfigError(f"Cannot read {path}: {e}") from e
    return parse_template_doorway_version(config_text, str(path))
