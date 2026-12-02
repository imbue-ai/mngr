"""Verify the backend and the front end word each holder of a workspace's backup lease alike.

A page shows the front end's sentence for the lease a workspace's backup state names, and the backend's for a
program of the desktop's that found the lease held. One task worded two ways would read as two tasks.
"""

import re
from pathlib import Path
from typing import Final

from imbue.minds.desktop_client.workspace_backup_lease import BackupLeaseHeldError
from imbue.minds.desktop_client.workspace_backup_lease import BackupLeaseHolder
from imbue.minds.desktop_client.workspace_backup_lease import backup_lease_holder_name

_FRONT_END_BACKUPS_PATH: Final[Path] = (
    Path(__file__).resolve().parents[2] / "frontend" / "src" / "platform" / "workspace" / "backups.ts"
)
_ACTIVITIES_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^const LEASE_HOLDER_ACTIVITIES[^=]*= \{$(.*?)^\};$", re.DOTALL | re.MULTILINE
)
_ACTIVITY_PATTERN: Final[re.Pattern[str]] = re.compile(r'"?([\w-]+)"?:\s*"([^"]+)",')


def test_the_backend_and_the_front_end_word_each_holder_of_the_backup_lease_alike() -> None:
    activities = _ACTIVITIES_PATTERN.search(_FRONT_END_BACKUPS_PATH.read_text())
    assert activities is not None
    front_end_sentence_by_holder_name = dict(_ACTIVITY_PATTERN.findall(activities.group(1)))

    assert set(front_end_sentence_by_holder_name) == {
        "setup",
        *(backup_lease_holder_name(holder) for holder in BackupLeaseHolder),
    }
    for holder_name, sentence in front_end_sentence_by_holder_name.items():
        assert str(BackupLeaseHeldError(holder_name)) == f"{sentence} Try again once it has finished."
