"""Whether syncing a folder would leave the workspace's disk nearly full.

A sync copies the folder onto the workspace's disk, which also holds every chat, app and agent the
workspace runs, and those stop working well once it fills. So before a sync starts, and whenever a
synced folder grows a lot, Imbue Studio asks the workspace how much room it has and how much of the
folder it already holds, and warns when what is still to come would leave less than
:data:`WORKSPACE_ROOM_FLOOR_BYTES`. It warns; it does not stop the sync.
"""

from typing import Final

from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.mngr.cli.output_helpers import format_size

WORKSPACE_ROOM_FLOOR_BYTES: Final[int] = 500 * 1024**2


class WorkspaceRoom(FrozenModel):
    """What the workspace's disk can still take, and what it already holds of one synced folder."""

    free_bytes: int = Field(ge=0, description="What can still be written to the disk the sync lands on")
    copy_bytes: int = Field(ge=0, description="What the workspace already holds of this folder; 0 when nothing")


def parse_workspace_room(answer: str) -> WorkspaceRoom | None:
    """Read the ``<free bytes> <copy bytes>`` line the room script prints; None for anything else."""
    words = answer.split()
    if len(words) != 2 or not all(word.isdigit() for word in words):
        return None
    return WorkspaceRoom(free_bytes=int(words[0]), copy_bytes=int(words[1]))


def workspace_room_script(active_path: str, inactive_path: str) -> str:
    """The shell script that prints ``<free bytes> <copy bytes>`` for one sync's landing place.

    Free space comes from the workspace's own ``disk-headroom``, which counts a cloud machine's disk
    quota as well as the filesystem; a workspace too old to have it falls back to ``df``. Both paths
    are already shell-quoted. The copy is the active directory, or the copy a turned-off sync set
    aside, which turning it on moves back.
    """
    return "\n".join(
        (
            f"copy=$(du -sb {active_path} 2>/dev/null || du -sb {inactive_path} 2>/dev/null || echo 0)",
            "copy=${copy%%[[:space:]]*}",
            'free=$(cd "$HOME/workspace" 2>/dev/null && uv run --no-sync disk-headroom --json "$HOME" 2>/dev/null'
            " | python3 -c 'import json,sys; print(json.load(sys.stdin)[\"free\"])' 2>/dev/null) || free=",
            '[ -n "$free" ] || free=$(df -PB1 "$HOME" | awk \'NR==2{print $4}\')',
            'printf "%s %s" "$free" "$copy"',
        )
    )


def describe_low_workspace_room(folder_bytes: int, is_lower_bound: bool, room: WorkspaceRoom) -> str | None:
    """One sentence warning that the sync would leave the workspace under the floor; None when it would not."""
    still_to_come = max(folder_bytes - room.copy_bytes, 0)
    if room.free_bytes - still_to_come >= WORKSPACE_ROOM_FLOOR_BYTES:
        return None
    floor = format_size(WORKSPACE_ROOM_FLOOR_BYTES)
    free = format_size(room.free_bytes)
    consequence = (
        "The workspace's chats and apps stop working well when its disk fills: "
        "free up space in the workspace, or sync a smaller folder."
    )
    if still_to_come == 0:
        return f"The workspace has only {free} free, less than {floor}. {consequence}"
    amount = f"{'at least ' if is_lower_bound else 'about '}{format_size(still_to_come)}"
    return (
        f"Syncing adds {amount} to the workspace, which has {free} free, "
        f"so it would leave less than {floor}. {consequence}"
    )
