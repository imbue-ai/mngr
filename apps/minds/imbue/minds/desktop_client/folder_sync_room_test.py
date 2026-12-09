from imbue.minds.desktop_client.folder_sync_room import WORKSPACE_ROOM_FLOOR_BYTES
from imbue.minds.desktop_client.folder_sync_room import WorkspaceRoom
from imbue.minds.desktop_client.folder_sync_room import describe_low_workspace_room
from imbue.minds.desktop_client.folder_sync_room import parse_workspace_room
from imbue.minds.desktop_client.folder_sync_room import workspace_room_script

_GIB = 1024**3


def test_parse_reads_free_and_copy_bytes() -> None:
    assert parse_workspace_room("2048 512\n") == WorkspaceRoom(free_bytes=2048, copy_bytes=512)


def test_parse_refuses_anything_else() -> None:
    assert parse_workspace_room("") is None
    assert parse_workspace_room("2048") is None
    assert parse_workspace_room("lots 0") is None


def test_no_warning_while_the_sync_leaves_at_least_the_floor() -> None:
    room = WorkspaceRoom(free_bytes=2 * _GIB, copy_bytes=0)

    assert describe_low_workspace_room(2 * _GIB - WORKSPACE_ROOM_FLOOR_BYTES, False, room) is None


def test_warns_when_what_is_still_to_come_would_cross_the_floor() -> None:
    room = WorkspaceRoom(free_bytes=1 * _GIB, copy_bytes=0)

    warning = describe_low_workspace_room(2 * _GIB, False, room)

    assert warning is not None
    assert warning.startswith("Syncing adds about 2.00 GB to the workspace, which has 1.00 GB free")


def test_what_the_workspace_already_holds_is_not_counted_again() -> None:
    room = WorkspaceRoom(free_bytes=1 * _GIB, copy_bytes=2 * _GIB)

    assert describe_low_workspace_room(2 * _GIB, False, room) is None


def test_a_workspace_already_below_the_floor_is_warned_about_without_an_amount() -> None:
    room = WorkspaceRoom(free_bytes=100 * 1024**2, copy_bytes=5 * _GIB)

    warning = describe_low_workspace_room(5 * _GIB, False, room)

    assert warning is not None
    assert warning.startswith("The workspace has only 100.0 MB free")


def test_a_partial_count_says_at_least() -> None:
    room = WorkspaceRoom(free_bytes=1 * _GIB, copy_bytes=0)

    warning = describe_low_workspace_room(3 * _GIB, True, room)

    assert warning is not None
    assert "at least 3.00 GB" in warning


def test_the_script_measures_both_copies_and_falls_back_to_df() -> None:
    script = workspace_room_script("'/a'", "'/b'")

    assert "du -sb '/a'" in script
    assert "du -sb '/b'" in script
    assert "disk-headroom --json" in script
    assert "df -PB1" in script
