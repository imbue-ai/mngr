from collections.abc import Sequence

from imbue.mngr_pair.api import LockFileAge
from imbue.mngr_pair.api import LockFileAgeReader
from imbue.mngr_pair.api import StaleLockFile


class FixedLockFileAgeReader(LockFileAgeReader):
    """Reports the same age for every lock file it is asked about, whatever is on disk; None means gone."""

    def __init__(self, age_seconds: float | None) -> None:
        self.age_seconds = age_seconds

    def read(self, lock_files: Sequence[StaleLockFile]) -> list[LockFileAge]:
        return [LockFileAge(lock_file=lock_file, age_seconds=self.age_seconds) for lock_file in lock_files]
