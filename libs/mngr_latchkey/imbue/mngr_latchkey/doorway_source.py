from enum import auto
from typing import Final

from pydantic import Field

from imbue.imbue_common.enums import UpperCaseStrEnum
from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure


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
