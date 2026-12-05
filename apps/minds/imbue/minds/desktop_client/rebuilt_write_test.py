import pytest

from imbue.minds.desktop_client.rebuilt_write import MovedCopy
from imbue.minds.desktop_client.rebuilt_write import REWRITE_LIMIT
from imbue.minds.desktop_client.rebuilt_write import WriteEnded
from imbue.minds.desktop_client.rebuilt_write import write_rebuilding_on_refusal
from imbue.minds.errors import StoredCopyKeptMovingError


def test_a_write_the_connector_accepts_is_made_once_on_the_copy_held() -> None:
    copies_written_on: list[tuple[int, int]] = []

    def attempt_write(current: int, refusal_count: int) -> WriteEnded[str] | MovedCopy[int]:
        copies_written_on.append((current, refusal_count))
        return WriteEnded(result=f"accepted on {current}")

    assert write_rebuilding_on_refusal(7, attempt_write) == "accepted on 7"
    assert copies_written_on == [(7, 0)]


def test_a_refused_write_is_built_again_on_the_copy_each_refusal_answered() -> None:
    copies_written_on: list[tuple[int, int]] = []

    def attempt_write(current: int, refusal_count: int) -> WriteEnded[str] | MovedCopy[int]:
        copies_written_on.append((current, refusal_count))
        if refusal_count < 2:
            return MovedCopy(stored=current + 10)
        return WriteEnded(result=f"accepted on {current}")

    assert write_rebuilding_on_refusal(7, attempt_write) == "accepted on 27"
    assert copies_written_on == [(7, 0), (17, 1), (27, 2)]


def test_a_copy_that_keeps_moving_is_given_up_after_the_limit_of_rebuilt_writes() -> None:
    copies_written_on: list[int] = []

    def attempt_write(current: int, refusal_count: int) -> WriteEnded[str] | MovedCopy[int]:
        copies_written_on.append(current)
        return MovedCopy(stored=current + 1)

    with pytest.raises(StoredCopyKeptMovingError):
        write_rebuilding_on_refusal(0, attempt_write)
    assert copies_written_on == list(range(REWRITE_LIMIT + 1))
