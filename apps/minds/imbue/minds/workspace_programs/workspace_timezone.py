"""Read or set the workspace's timezone: the zone its clock runs on, and whether the user chose it.

``data/.state/user_timezone`` names the zone. The template's bootstrap applies it at every boot,
and the client that creates a workspace writes it once, with that computer's zone. Beside it,
``data/.state/user_timezone_source`` holds ``user`` once the user has chosen the zone themselves
(Imbue Studio's Workspace settings, or an agent the user asked). Without that file the zone is
inherited from a computer, so a client whose own zone differs offers to switch the workspace to
it. A client never switches the zone without being asked.

A set also applies the zone to the running container the way the bootstrap does at boot: it
points ``/etc/localtime`` at the zone's file and writes the name to ``/etc/timezone``. A program
started after that runs on the new zone, and so does each routine tick. A service or agent that
was already running keeps the zone it started with until it restarts.
"""

import os
import sys
import tempfile
from collections.abc import Generator
from collections.abc import Sequence
from contextlib import contextmanager
from enum import StrEnum
from enum import auto
from pathlib import Path
from typing import Final
from zoneinfo import ZoneInfo
from zoneinfo import ZoneInfoNotFoundError

from imbue.minds.workspace_programs.program_support import argv_value
from imbue.minds.workspace_programs.program_support import emit_marker_json
from imbue.minds.workspace_programs.program_support import has_argv_flag

TIMEZONE_RESULT_MARKER: Final[str] = "MINDS_WORKSPACE_TIMEZONE_JSON:"

# Relative to the workspace root, which is where ``mngr exec`` runs a program.
USER_TIMEZONE_PATH: Final[str] = "data/.state/user_timezone"
USER_TIMEZONE_SOURCE_PATH: Final[str] = "data/.state/user_timezone_source"
USER_TIMEZONE_SOURCE_CHOSEN_BY_USER: Final[str] = "user"

LOCALTIME_PATH: Final[str] = "/etc/localtime"
TIMEZONE_NAME_PATH: Final[str] = "/etc/timezone"
ZONEINFO_DIR: Final[str] = "/usr/share/zoneinfo"

_WRITTEN_FILE_MODE: Final[int] = 0o644

SET_FLAG: Final[str] = "--set"
CHOSEN_BY_USER_FLAG: Final[str] = "--chosen-by-user"


class TimezoneSetOutcome(StrEnum):
    """What a program run did about a requested zone."""

    NOT_REQUESTED = auto()
    APPLIED = auto()
    UNKNOWN_ZONE = auto()
    FAILED = auto()


def parse_timezone_set_outcome(raw: object) -> TimezoneSetOutcome:
    """The outcome an answer names; anything unrecognized reads as ``FAILED``."""
    for outcome in TimezoneSetOutcome:
        if raw == outcome.value:
            return outcome
    return TimezoneSetOutcome.FAILED


def _read_stripped_text(path: str) -> str:
    """A small file's stripped text; empty when it is absent or cannot be read."""
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()
    except (OSError, UnicodeDecodeError):
        return ""


def read_workspace_timezone_facts(
    user_timezone_path: str, user_timezone_source_path: str, timezone_name_path: str
) -> dict[str, object]:
    """The zone on file, whether the user chose it, and the zone the running container reports."""
    return {
        "timezone": _read_stripped_text(user_timezone_path),
        "is_chosen_by_user": _read_stripped_text(user_timezone_source_path) == USER_TIMEZONE_SOURCE_CHOSEN_BY_USER,
        "container_timezone": _read_stripped_text(timezone_name_path),
    }


def is_known_zone_name(zone_name: str, zoneinfo_dir: str) -> bool:
    """Whether ``zone_name`` is a zone this container's zoneinfo database can apply."""
    try:
        ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        # OSError: a database area such as ``Europe`` names a directory, not a zone.
        return False
    return Path(zoneinfo_dir, zone_name).is_file()


@contextmanager
def _removed_on_failure(scratch_path: str) -> Generator[None, None, None]:
    """Remove ``scratch_path`` when the block fails: its name is unique, so no later run would."""
    try:
        yield
    except OSError:
        os.unlink(scratch_path)
        raise


def _write_text_atomically(path: str, text: str) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    # A unique scratch per write: two computers setting the zone at once must not share a tmp path.
    handle, scratch = tempfile.mkstemp(dir=directory, prefix="." + os.path.basename(path) + ".", suffix=".tmp")
    with _removed_on_failure(scratch):
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            # mkstemp makes the scratch owner-only; /etc/timezone and the state files are world-readable.
            os.fchmod(out.fileno(), _WRITTEN_FILE_MODE)
            out.write(text)
        os.replace(scratch, path)


def _point_localtime_at_zone(zone_file: str, localtime_path: str) -> None:
    """Swap the localtime link in one rename, so no reader ever finds it missing."""
    # Per process, so two concurrent sets never unlink each other's scratch link.
    scratch_link = f"{localtime_path}.minds-tmp-{os.getpid()}"
    if os.path.lexists(scratch_link):
        os.unlink(scratch_link)
    os.symlink(zone_file, scratch_link)
    with _removed_on_failure(scratch_link):
        os.replace(scratch_link, localtime_path)


def set_workspace_timezone(
    zone_name: str,
    is_chosen_by_user: bool,
    user_timezone_path: str,
    user_timezone_source_path: str,
    localtime_path: str,
    timezone_name_path: str,
    zoneinfo_dir: str,
) -> tuple[TimezoneSetOutcome, str]:
    """Apply ``zone_name`` to the running container, then record it (and who chose it) for later boots.

    The container is changed first: when that fails, the files stay as they were, so the next boot
    does not switch to a zone the user was told could not be set.
    """
    if not is_known_zone_name(zone_name, zoneinfo_dir):
        return TimezoneSetOutcome.UNKNOWN_ZONE, f"{zone_name!r} is not a timezone this workspace knows"
    try:
        _point_localtime_at_zone(os.path.join(zoneinfo_dir, zone_name), localtime_path)
        _write_text_atomically(timezone_name_path, zone_name + "\n")
        _write_text_atomically(user_timezone_path, zone_name + "\n")
        if is_chosen_by_user:
            _write_text_atomically(user_timezone_source_path, USER_TIMEZONE_SOURCE_CHOSEN_BY_USER + "\n")
        elif os.path.lexists(user_timezone_source_path):
            os.unlink(user_timezone_source_path)
        else:
            pass
    except OSError as e:
        return TimezoneSetOutcome.FAILED, f"could not apply {zone_name!r}: {e}"
    return TimezoneSetOutcome.APPLIED, ""


def main(argv: Sequence[str]) -> None:
    requested_zone = argv_value(argv, SET_FLAG, "")
    outcome, error = (
        set_workspace_timezone(
            requested_zone,
            has_argv_flag(argv, CHOSEN_BY_USER_FLAG),
            user_timezone_path=USER_TIMEZONE_PATH,
            user_timezone_source_path=USER_TIMEZONE_SOURCE_PATH,
            localtime_path=LOCALTIME_PATH,
            timezone_name_path=TIMEZONE_NAME_PATH,
            zoneinfo_dir=ZONEINFO_DIR,
        )
        if requested_zone
        else (TimezoneSetOutcome.NOT_REQUESTED, "")
    )
    emit_marker_json(
        TIMEZONE_RESULT_MARKER,
        {
            "schema": 1,
            **read_workspace_timezone_facts(USER_TIMEZONE_PATH, USER_TIMEZONE_SOURCE_PATH, TIMEZONE_NAME_PATH),
            "set_outcome": outcome.value,
            "set_error": error,
        },
    )


if __name__ == "__main__":
    main(sys.argv[1:])
