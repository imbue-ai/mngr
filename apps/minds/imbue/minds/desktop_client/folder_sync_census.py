"""Count the local side of a synced folder before it is synced and after settled passes."""

import os
import stat
import time
from collections.abc import Generator
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Final

from loguru import logger
from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.mngr.cli.output_helpers import format_size

CENSUS_MAX_FILES: Final[int] = 200_000
CENSUS_MAX_SECONDS: Final[float] = 3.0

EXCLUDED_GIT_ENTRY: Final[str] = ".git"

LARGE_ADDITION_MIN_FILES: Final[int] = 10_000
LARGE_ADDITION_MIN_BYTES: Final[int] = 5 * 1024**3


class FolderCensus(FrozenModel):
    """What one walk of a folder found."""

    root_id: tuple[int, int] = Field(frozen=True, description="Device and inode of the directory counted")
    file_count: int = Field(frozen=True, description="Regular files found, not counting directories or links")
    total_bytes: int = Field(frozen=True, description="Their combined size")
    is_complete: bool = Field(
        frozen=True,
        description="False when the walk stopped at its file or time limit, so the counts are a lower bound",
    )


class FolderGrowth(FrozenModel):
    """A large addition between two censuses of one folder."""

    file_count: int = Field(frozen=True, description="How many files came")
    byte_count: int = Field(frozen=True, description="How many bytes came; 0 when the folder shrank in bytes")
    is_lower_bound: bool = Field(
        default=False,
        frozen=True,
        description="True when the folder grew past what a census counts, so the counts are a lower bound",
    )


def _walk_file_sizes(folder: Path) -> Generator[int | None, None, None]:
    """Yield each file's size and yield None for other entries and before opening each directory."""
    pending = [folder]
    while pending:
        yield None
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                size = None
                if entry.name != EXCLUDED_GIT_ENTRY:
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(Path(entry.path))
                    if stat.S_ISREG(info.st_mode):
                        size = info.st_size
                yield size


def folder_census_slices(folder: Path, max_files: int, max_seconds: float) -> Generator[FolderCensus, None, None]:
    """Yield cumulative counts at each time limit and when the walk finishes or reaches its file cap."""
    deadline = time.monotonic() + max_seconds

    file_count = 0
    total_bytes = 0
    is_complete = False
    try:
        root = folder.stat()
        with closing(_walk_file_sizes(folder)) as sizes:
            while not is_complete:
                for size in sizes:
                    if size is not None:
                        file_count += 1
                        total_bytes += size
                    if file_count >= max_files or time.monotonic() >= deadline:
                        break
                else:
                    is_complete = True
                if not os.path.samestat(root, folder.stat()):
                    return
                yield FolderCensus(
                    root_id=(root.st_dev, root.st_ino),
                    file_count=file_count,
                    total_bytes=total_bytes,
                    is_complete=is_complete,
                )
                if file_count >= max_files:
                    return
                deadline = time.monotonic() + max_seconds
    except OSError as e:
        logger.debug("Could not count synced folder {}: {}", folder, e)


def take_folder_census(folder: Path, max_files: int, max_seconds: float) -> FolderCensus | None:
    """Take one bounded count for setup or confirmation."""
    with closing(folder_census_slices(folder, max_files, max_seconds)) as slices:
        return next(slices, None)


@pure
def assess_folder_growth(reference: FolderCensus, current: FolderCensus) -> FolderGrowth | None:
    """The large addition from ``reference`` to ``current``, or None when there is none to report.

    An incomplete ``current`` stopped at a limit, so it is a lower bound on
    what the folder holds and a folder that grew past the limit is reported as
    an addition of at least the difference. Nothing is measured from an
    incomplete ``reference``, nor across a different folder at the same path.
    """
    if not reference.is_complete or reference.root_id != current.root_id:
        return None
    added_files = current.file_count - reference.file_count
    added_bytes = current.total_bytes - reference.total_bytes
    if added_files >= LARGE_ADDITION_MIN_FILES or added_bytes >= LARGE_ADDITION_MIN_BYTES:
        return FolderGrowth(
            file_count=max(added_files, 0),
            byte_count=max(added_bytes, 0),
            is_lower_bound=not current.is_complete,
        )
    return None


@pure
def describe_folder_census(census: FolderCensus) -> str:
    """How much a folder holds, as the sentence the confirmation before syncing it shows."""
    size = format_size(census.total_bytes)
    files = "1 file" if census.file_count == 1 else f"{census.file_count:,} files"
    lower_bound = "" if census.is_complete else "at least "
    return f"This folder holds {lower_bound}{files} ({lower_bound}{size})."


@pure
def describe_folder_growth(growth: FolderGrowth, since: datetime, now: datetime) -> str:
    """The one line a large addition is reported with, on the folder's row and in the activity feed."""
    since_label = f"{since:%-I:%M %p}" if since.date() == now.date() else f"{since:%b %-d, %-I:%M %p}"
    lower_bound = "at least " if growth.is_lower_bound else ""
    if growth.file_count == 0:
        # Bytes alone: files already there grew.
        amount = format_size(growth.byte_count)
    else:
        files = "1 file" if growth.file_count == 1 else f"{growth.file_count:,} files"
        size = f" ({lower_bound}{format_size(growth.byte_count)})" if growth.byte_count > 0 else ""
        amount = f"{files}{size}"
    return f"{lower_bound.capitalize()}{amount} added since {since_label}, on this computer and in the workspace."
