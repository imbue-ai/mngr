"""Unit tests for counting a synced folder and judging when it grew a lot."""

from contextlib import closing
from datetime import datetime
from datetime import timedelta
from pathlib import Path

from imbue.minds.desktop_client.folder_sync_census import FolderCensus
from imbue.minds.desktop_client.folder_sync_census import FolderGrowth
from imbue.minds.desktop_client.folder_sync_census import LARGE_ADDITION_MIN_BYTES
from imbue.minds.desktop_client.folder_sync_census import LARGE_ADDITION_MIN_FILES
from imbue.minds.desktop_client.folder_sync_census import assess_folder_growth
from imbue.minds.desktop_client.folder_sync_census import describe_folder_census
from imbue.minds.desktop_client.folder_sync_census import describe_folder_growth
from imbue.minds.desktop_client.folder_sync_census import folder_census_slices
from imbue.minds.desktop_client.folder_sync_census import take_folder_census


def _census(file_count: int, total_bytes: int = 0, is_complete: bool = True) -> FolderCensus:
    return FolderCensus(root_id=(1, 1), file_count=file_count, total_bytes=total_bytes, is_complete=is_complete)


def test_census_counts_files_in_nested_folders_and_their_bytes(tmp_path: Path) -> None:
    folder = tmp_path / "notes"
    (folder / "a" / "b").mkdir(parents=True)
    (folder / "top.txt").write_text("12345")
    (folder / "a" / "one.txt").write_text("12")
    (folder / "a" / "b" / "two.txt").write_text("1")

    census = take_folder_census(folder, max_files=1000, max_seconds=10.0)

    assert census is not None
    assert census.is_complete
    assert (census.file_count, census.total_bytes) == (3, 8)


def test_census_skips_what_the_sync_skips(tmp_path: Path) -> None:
    """``.git`` is excluded from every sync and links stay on their side, so neither is counted."""
    folder = tmp_path / "notes"
    (folder / ".git").mkdir(parents=True)
    (folder / ".git" / "HEAD").write_text("ref")
    (folder / "worktree").mkdir()
    (folder / "worktree" / ".git").write_text("gitdir: /repo/.git/worktrees/notes")
    (folder / "real.txt").write_text("x")
    (folder / "link.txt").symlink_to(folder / "real.txt")

    census = take_folder_census(folder, max_files=1000, max_seconds=10.0)
    assert census is not None
    assert (census.file_count, census.total_bytes) == (1, 1)


def test_census_stops_at_its_file_limit_and_says_so(tmp_path: Path) -> None:
    for index in range(10):
        (tmp_path / f"f{index}").write_text("x")

    census = take_folder_census(tmp_path, max_files=4, max_seconds=10.0)

    assert census is not None
    assert census.file_count == 4
    assert census.is_complete is False


def test_census_deadline_applies_to_empty_directories(tmp_path: Path) -> None:
    census = take_folder_census(tmp_path, max_files=1000, max_seconds=0.0)

    assert census is not None and not census.is_complete


def test_resumed_census_discards_a_replaced_root(tmp_path: Path) -> None:
    folder = tmp_path / "notes"
    folder.mkdir()
    (folder / "file.txt").touch()
    with closing(folder_census_slices(folder, max_files=1000, max_seconds=0.0)) as slices:
        first_file = next(census for census in slices if census.file_count > 0)
        assert not first_file.is_complete
        folder.rename(tmp_path / "original-notes")
        folder.mkdir()
        assert next(slices, None) is None


def test_a_different_folder_at_the_same_path_is_not_measured_against_the_old_one(tmp_path: Path) -> None:
    folder = tmp_path / "photos"
    folder.mkdir()
    for index in range(100):
        (folder / f"{index}.jpg").touch()
    before = take_folder_census(folder, max_files=1000, max_seconds=10)
    assert before is not None and before.file_count == 100

    moved = folder.rename(tmp_path / "moved-photos")
    assert take_folder_census(folder, max_files=1000, max_seconds=10) is None
    folder.mkdir()
    for index in range(20_000):
        (folder / f"{index}.jpg").touch()
    replacement = take_folder_census(folder, max_files=100_000, max_seconds=10)
    assert replacement is not None and replacement.file_count == 20_000
    assert assess_folder_growth(before, replacement) is None
    assert len(list(moved.iterdir())) == 100


def test_many_files_added_is_large_growth() -> None:
    growth = assess_folder_growth(_census(10), _census(10 + LARGE_ADDITION_MIN_FILES))

    assert growth is not None
    assert growth.file_count == LARGE_ADDITION_MIN_FILES


def test_fewer_files_added_than_the_threshold_is_not_reported() -> None:
    assert assess_folder_growth(_census(10), _census(10 + LARGE_ADDITION_MIN_FILES - 1)) is None


def test_a_folder_that_shrank_is_not_reported() -> None:
    assert assess_folder_growth(_census(5000, total_bytes=5000), _census(0)) is None


def test_a_few_very_large_files_added_is_large_growth() -> None:
    growth = assess_folder_growth(_census(10), _census(12, total_bytes=LARGE_ADDITION_MIN_BYTES))

    assert growth is not None
    assert growth.byte_count == LARGE_ADDITION_MIN_BYTES


def test_nothing_is_measured_from_a_count_that_stopped_at_its_limit() -> None:
    assert assess_folder_growth(_census(200_000, is_complete=False), _census(400_000)) is None


def test_a_folder_that_grows_past_the_count_is_reported_as_at_least_that_addition() -> None:
    growth = assess_folder_growth(_census(1_000, total_bytes=10), _census(200_000, total_bytes=20, is_complete=False))

    assert growth == FolderGrowth(file_count=199_000, byte_count=10, is_lower_bound=True)


def test_the_census_sentence_says_how_much_the_folder_holds() -> None:
    assert (
        describe_folder_census(_census(12_400, total_bytes=3 * 1024**3)) == "This folder holds 12,400 files (3.00 GB)."
    )
    assert describe_folder_census(_census(1, total_bytes=10)) == "This folder holds 1 file (10 B)."


def test_the_census_sentence_gives_an_inclusive_lower_bound_at_the_file_limit(tmp_path: Path) -> None:
    folder = tmp_path / "notes"
    folder.mkdir()
    (folder / "only-file").write_bytes(bytes(1024))
    census = take_folder_census(folder, max_files=1, max_seconds=10.0)

    assert census is not None and not census.is_complete
    assert describe_folder_census(census) == "This folder holds at least 1 file (at least 1.0 KB)."


def test_the_growth_sentence_counts_what_came_and_since_when() -> None:
    now = datetime(2026, 11, 16, 14, 30)
    growth = FolderGrowth(file_count=12_400, byte_count=2048)

    sentence = describe_folder_growth(growth, since=datetime(2026, 11, 16, 14, 2), now=now)

    assert sentence == "12,400 files (2.0 KB) added since 2:02 PM, on this computer and in the workspace."


def test_the_growth_sentence_names_the_day_when_it_is_not_today() -> None:
    now = datetime(2026, 11, 16, 9, 0)
    growth = FolderGrowth(file_count=12_000, byte_count=0)

    sentence = describe_folder_growth(growth, since=now - timedelta(days=1), now=now)

    assert sentence == "12,000 files added since Nov 15, 9:00 AM, on this computer and in the workspace."


def test_the_growth_sentence_says_at_least_for_a_lower_bound() -> None:
    now = datetime(2026, 11, 16, 14, 30)
    growth = FolderGrowth(file_count=199_000, byte_count=2048, is_lower_bound=True)

    sentence = describe_folder_growth(growth, since=datetime(2026, 11, 16, 14, 2), now=now)

    assert (
        sentence
        == "At least 199,000 files (at least 2.0 KB) added since 2:02 PM, on this computer and in the workspace."
    )


def test_the_growth_sentence_gives_only_the_size_when_no_files_came() -> None:
    now = datetime(2026, 11, 16, 14, 30)
    growth = FolderGrowth(file_count=0, byte_count=6 * 1024**3)

    sentence = describe_folder_growth(growth, since=datetime(2026, 11, 16, 14, 2), now=now)

    assert sentence == "6.00 GB added since 2:02 PM, on this computer and in the workspace."
